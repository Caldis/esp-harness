#include "harness/fw_update_console.h"
#include "esp_ota_ops.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_log.h"
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static fw_update_console_hooks_t hooks;

/* 设备端更新 (OTA) ───────────────────────────────────────────────────────
 *
 * 主机发一行 `ota begin <bytes> <sha256_hex>`; 设备切更新画面, 整段前置擦除
 * (秒级, 屏幕上走 PREPARING 扫动条), 回 OK: update prepared ... tag=OTA_READY
 * 之后控制台让出给裸流, 由 ota_stream_sink 一直接收, 收满校验通过再切启动槽、
 * 回 OK: update complete ... 然后重启。线协议与画面见
 * docs/specs/2026-10-03-device-ota-update-screen.md。 */
#define OTA_DRAIN_TIMEOUT_US (15*1000*1000)
#define OTA_HOLD_DEFAULT_MS 1200u
/* 更新成功后画面停在满条上的时间, 之后重启。`ota begin` 的第 4 个参数可以调大它:
 * 主机趁这段时间截图 (整屏黑 + Logo + 满条) 再等重启, 产品路径用默认值。 */
static uint32_t ota_hold_ms=OTA_HOLD_DEFAULT_MS;
static char ota_expected_hex[65];
static bool ota_stream_reported;
static int64_t ota_last_rx_us;

const char *fw_update_state_name(fw_update_state_t state){
    switch(state){
    case FW_UPDATE_PREPARING:return "preparing";
    case FW_UPDATE_RECEIVING:return "receiving";
    case FW_UPDATE_DONE:return "done";
    case FW_UPDATE_FAILED:return "failed";
    default:return "idle";
    }
}
int fw_update_console_status_command(const console_args_t *args){
    if(args->argc!=1){console_reply_err("usage: ?ota");return -1;}
    fw_update_status_t status;fw_update_status(&status);
    const esp_partition_t *running=esp_ota_get_running_partition();
    console_reply_ok("state=%s percent=%d bytes=%lu total=%lu slot=%s running=%s err=%s tag=OTA",
        fw_update_state_name(status.state),status.percent,(unsigned long)status.received,
        (unsigned long)status.total,status.slot,running?running->label:"none",
        status.state==FW_UPDATE_FAILED&&status.error[0]?status.error:"none");
    return 0;
}
/* 裸流接收者, 跑在 console task 上: 这里的每一个字节都是镜像, 不能再当命令解析。 */
/* 窗口式流控的回执: 设备每消费 OTA_ACK_UNIT 字节就往回发一行 "+"。
 *
 * 为什么必须要它: 本 IDF 的 USB-Serial-JTAG ISR (esp_driver_usb_serial_jtag/src/
 * usb_serial_jtag.c:150) 把 RX FIFO 搬进环形缓冲时**忽略 xRingbufferSendFromISR 的
 * 返回值** —— 环满了就直接丢字节, 硬件也不会因此回压主机。实测(2026-10-03 真机):
 * 主机全速推 2.34 MB 时设备只收到约 97%, 结尾 15 s 静默判失败; 主机每 4 KB 睡 1 ms
 * 仍有零星丢失。所以主机必须按设备消费的额度来发: 主机保证"已写未确认"<=512 B,
 * 环缓冲(1 KB)就永远不会满, 一个字节也不会丢。 */
#define OTA_ACK_UNIT 512u
static uint32_t ota_ack_pending;

/* 更新成功后延后重启: 不能在这里 vTaskDelay —— 那会把 console task 堵住整整 hold_ms,
 * 主机想趁这段时间截图 (?dump) 就进不来。改成一次性定时器, console task 立刻回到
 * 行模式, 屏幕由 UI task 的轮询继续停在满条上, 到点重启。 */
static esp_timer_handle_t ota_reboot_timer;
static void ota_reboot_cb(void *arg){
    (void)arg;
    esp_restart();
}
static void ota_schedule_reboot(uint32_t hold_ms){
    if(!hold_ms){esp_restart();return;}
    if(!ota_reboot_timer){
        esp_timer_create_args_t args={.callback=ota_reboot_cb,.name="ota-reboot"};
        if(esp_timer_create(&args,&ota_reboot_timer)!=ESP_OK){
            ESP_LOGW("fw_update.console","ota reboot timer unavailable; rebooting now");
            esp_restart();
            return;
        }
    }
    if(esp_timer_start_once(ota_reboot_timer,(uint64_t)hold_ms*1000)!=ESP_OK){
        ESP_LOGW("fw_update.console","ota reboot timer start failed; rebooting now");
        esp_restart();
    }
}

static size_t ota_stream_sink(const uint8_t *data,size_t len){
    size_t eaten=fw_update_feed(data,len);
    if(len){
        ota_last_rx_us=esp_timer_get_time();
        /* 已经吃进去的字节立刻记账发回执: 失败排空期间也要发, 主机才能把余量发完。 */
        ota_ack_pending+=(uint32_t)eaten;
        while(ota_ack_pending>=OTA_ACK_UNIT){
            ota_ack_pending-=OTA_ACK_UNIT;
            console_write_raw("+\n",2);
        }
    }
    fw_update_status_t status;fw_update_status(&status);
    if(!ota_stream_reported&&(status.state==FW_UPDATE_DONE||status.state==FW_UPDATE_FAILED)){
        ota_stream_reported=true;
        if(hooks.finished)hooks.finished(status.state==FW_UPDATE_DONE);
        if(status.state==FW_UPDATE_DONE){
            console_reply_ok("update complete slot=%s bytes=%lu sha256=%s reboot=1 tag=OTA_DONE",
                status.slot,(unsigned long)status.received,ota_expected_hex);
            fflush(stdout);
            console_protocol_stream_end();
            ota_schedule_reboot(ota_hold_ms);
        } else {
            /* 失败不切启动、不重启; 剩余声明字节继续丢弃, 让主机发完读到这一行。 */
            console_reply_err("update failed: %s tag=OTA_FAILED",status.error[0]?status.error:"unknown");
        }
        return eaten;
    }
    if(status.state==FW_UPDATE_DONE)console_protocol_stream_end();
    else if(status.state==FW_UPDATE_FAILED&&
        (status.received>=status.total||esp_timer_get_time()-ota_last_rx_us>=OTA_DRAIN_TIMEOUT_US)){
        /* 丢完声明字节就回行模式; 主机掉线 (不再有字节) 也等够同样的时间就走,
         * 不然控制台会永远停在裸流里, 连 ?ping 都进不来。 */
        ESP_LOGW("fw_update.console","update stream closed with state=%s received=%lu/%lu",
                 fw_update_state_name(status.state),(unsigned long)status.received,(unsigned long)status.total);
        console_protocol_stream_end();
    }
    return eaten;
}
int fw_update_console_command(const console_args_t *args){
    if((args->argc!=4&&args->argc!=5)||strcmp(args->argv[1],"begin")){
        console_reply_err("usage: ota begin <bytes> <sha256_hex> [hold_ms]");
        return -1;
    }
    errno=0;char *end=NULL;
    unsigned long bytes=strtoul(args->argv[2],&end,10);
    if(errno||end==args->argv[2]||*end||!bytes||bytes>0xFFFFFFFFul){
        console_reply_err("invalid byte count: %s",args->argv[2]);
        return -1;
    }
    if(strlen(args->argv[3])!=64){console_reply_err("invalid sha256: %s",args->argv[3]);return -1;}
    ota_hold_ms=OTA_HOLD_DEFAULT_MS;
    if(args->argc==5){
        errno=0;unsigned long hold=strtoul(args->argv[4],&end,10);
        if(errno||end==args->argv[4]||*end||hold>60000ul){
            console_reply_err("invalid hold_ms (0..60000): %s",args->argv[4]);
            return -1;
        }
        ota_hold_ms=(uint32_t)hold;
    }
    /* 画面先起: esp_ota_begin 的整段擦除是秒级, 这段时间屏幕上就该是扫动条。
     * 画面失败不拦更新 —— 它是给人看的, 不是协议的一部分。 */
    char error[64]={0};
    fw_update_status_t before;fw_update_status(&before);
    if(before.state==FW_UPDATE_DONE){console_reply_err("reboot pending");return -1;}
    if(hooks.prepare&&!hooks.prepare(error,sizeof(error))){console_reply_err("%s",error);return -1;}
    if(hooks.show)hooks.show();
    if(!fw_update_begin((uint32_t)bytes,args->argv[3],error,sizeof(error))){
        console_reply_err("%s",error);
        if(hooks.hide)hooks.hide();
        if(hooks.finished)hooks.finished(false);
        return -1;
    }
    const esp_partition_t *slot=esp_ota_get_next_update_partition(NULL);
    fw_update_status_t status;fw_update_status(&status);
    snprintf(ota_expected_hex,sizeof(ota_expected_hex),"%s",args->argv[3]);
    ota_stream_reported=false;ota_last_rx_us=esp_timer_get_time();ota_ack_pending=0;
    console_reply_ok("update prepared slot=%s offset=0x%lx bytes=%lu sha256=%s tag=OTA_READY",
        status.slot,slot?(unsigned long)slot->address:0ul,(unsigned long)bytes,ota_expected_hex);
    fflush(stdout);   /* OK 行必须先出去, 主机看到它才开始推裸流 */
    console_protocol_stream_begin(ota_stream_sink);
    return 0;
}

void fw_update_console_configure(const fw_update_console_hooks_t *callbacks){
    hooks=callbacks?*callbacks:(fw_update_console_hooks_t){0};
}
void fw_update_console_register(const fw_update_console_hooks_t *callbacks){
    fw_update_console_configure(callbacks);
    static const console_cmd_t commands[]={
        {"ota",fw_update_console_command,"begin <bytes> <sha256_hex> [hold_ms 0..60000]: receive exactly <bytes> raw bytes into the other app slot; tag=OTA_READY then OTA_DONE/OTA_FAILED"},
        {"?ota",fw_update_console_status_command,"device update state/percent/bytes/slot/running/err; tag=OTA"},
    };
    for(unsigned i=0;i<sizeof(commands)/sizeof(commands[0]);i++)console_protocol_register(&commands[i]);
}
