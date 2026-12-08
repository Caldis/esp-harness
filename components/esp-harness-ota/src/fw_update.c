/* 设备端更新实现 ────────────────────────────────────────────────────────
 *
 * IDLE → PREPARING (esp_ota_begin, 整段前置擦除, 秒级) → RECEIVING (按块
 * esp_ota_write + 增量 SHA-256) → DONE (esp_ota_end + 比对 + 切启动槽)。
 * 任一步失败: esp_ota_abort, 发布 FAILED, 不切启动、不重启; 此后继续吞掉
 * 声明里的剩余字节 (不写 flash), 让主机把剩下的发完再读到 ERR。
 *
 * 版本事实: 本 IDF (v6.0.1) 带的 mbedtls 是 4.0, 公开头里没有 mbedtls_sha256_*,
 * 增量哈希只能用 PSA (psa_hash_*), 与 components/app_update/esp_ota_ops.c 同路。
 */
#include "harness/fw_update.h"

#include "esp_log.h"
#include "esp_ota_ops.h"
#include "esp_partition.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "psa/crypto.h"

#include <ctype.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>

static const char *TAG="fw_update";

/* 一次 esp_ota_write 最多写多少字节。规格上限 16 KB, 这里取 4 KB: 写 flash 期间
 * 控制台任务读不了串口, 单次写越短, USB-Serial-JTAG 接收环被填满的窗口越小。 */
#define FW_UPDATE_CHUNK_BYTES 4096
/* 裸流静默超时: 15 s 收不到任何字节即判失败 (主机掉线也能自己回到行模式)。 */
#define FW_UPDATE_SILENCE_US (15*1000*1000)
#define FW_UPDATE_SHA256_HEX 64
#define FW_UPDATE_SHA256_BYTES 32

/* 跨任务发布的状态副本: 自旋锁只护着这一份结构, 不含任何 flash 或哈希工作。 */
static portMUX_TYPE s_lock=portMUX_INITIALIZER_UNLOCKED;
static fw_update_status_t s_status;

/* 下面这些只有 console task 用, 不需要锁。 */
static const esp_partition_t *s_partition;
static esp_ota_handle_t s_handle;
static psa_hash_operation_t s_hash;
static bool s_hash_open,s_draining;
static char s_expected[FW_UPDATE_SHA256_HEX+1];
static int64_t s_last_byte_us;

static void fail_text(const char *reason){
    char bounded[sizeof(s_status.error)];
    snprintf(bounded,sizeof(bounded),"%s",reason);
    portENTER_CRITICAL(&s_lock);
    s_status.state=FW_UPDATE_FAILED;
    memcpy(s_status.error,bounded,sizeof(s_status.error));
    portEXIT_CRITICAL(&s_lock);
}
/* 失败即放弃: 释放 OTA 句柄与哈希上下文, 之后只数不写。 */
static void abandon(const char *fmt,...){
    char reason[sizeof(s_status.error)];
    va_list ap;va_start(ap,fmt);vsnprintf(reason,sizeof(reason),fmt,ap);va_end(ap);
    if(s_handle){esp_ota_abort(s_handle);s_handle=0;}
    if(s_hash_open){psa_hash_abort(&s_hash);s_hash_open=false;}
    s_draining=true;
    fail_text(reason);
    ESP_LOGE(TAG,"update failed: %s",reason);
}
/* begin 的失败要同时回给调用者 (ERR 行的 reason)。 */
static bool begin_fail(char *err,size_t err_len,const char *reason){
    fail_text(reason);
    if(err&&err_len)snprintf(err,err_len,"%s",reason);
    ESP_LOGE(TAG,"begin refused: %s",reason);
    return false;
}
static void status_progress(uint32_t received,uint32_t total){
    int percent=total?(int)((uint64_t)received*100/total):0;
    portENTER_CRITICAL(&s_lock);
    s_status.received=received;s_status.percent=percent;
    portEXIT_CRITICAL(&s_lock);
}

uint32_t fw_update_capacity(void){
    const esp_partition_t *running=esp_ota_get_running_partition();
    const esp_partition_t *next=esp_ota_get_next_update_partition(NULL);
    return next&&next!=running?(uint32_t)next->size:0;
}

void fw_update_status(fw_update_status_t *out){
    if(!out)return;
    portENTER_CRITICAL(&s_lock);
    *out=s_status;
    portEXIT_CRITICAL(&s_lock);
    if(!out->slot[0]){
        /* 还没开始过: 报下一个可写槽, 主机据此判断这台设备能不能做设备端更新。 */
        const esp_partition_t *running=esp_ota_get_running_partition();
        const esp_partition_t *next=esp_ota_get_next_update_partition(NULL);
        snprintf(out->slot,sizeof(out->slot),"%s",(next&&next!=running)?next->label:"none");
    }
}

bool fw_update_begin(uint32_t size,const char *sha256_hex,char *err,size_t err_len){
    if(err&&err_len)err[0]=0;
    if(!size||!sha256_hex||strlen(sha256_hex)!=FW_UPDATE_SHA256_HEX)
        return begin_fail(err,err_len,"invalid size or sha256");
    for(unsigned k=0;k<FW_UPDATE_SHA256_HEX;k++){
        if(!isxdigit((unsigned char)sha256_hex[k]))return begin_fail(err,err_len,"invalid sha256");
        s_expected[k]=(char)tolower((unsigned char)sha256_hex[k]);
    }
    s_expected[FW_UPDATE_SHA256_HEX]=0;

    portENTER_CRITICAL(&s_lock);
    fw_update_state_t state=s_status.state;
    portEXIT_CRITICAL(&s_lock);
    if(state==FW_UPDATE_PREPARING||state==FW_UPDATE_RECEIVING)
        return begin_fail(err,err_len,"update already in progress");

    /* 目标槽必须是"另一个"。只有 ota_0 一个槽且正跑它时, 这个查询会返回正在运行的
     * 分区 (esp_ota_ops.c:922-945), 那种表不能做设备端更新, 换表是 esptool 路径的事。 */
    const esp_partition_t *running=esp_ota_get_running_partition();
    const esp_partition_t *next=esp_ota_get_next_update_partition(NULL);
    if(!next||next==running)return begin_fail(err,err_len,"no update slot");
    if(size>(uint32_t)next->size)return begin_fail(err,err_len,"image larger than slot");

    char reason[sizeof(s_status.error)],slot[sizeof(s_status.slot)];
    snprintf(slot,sizeof(slot),"%s",next->label);
    psa_status_t crypto=psa_crypto_init();
    if(crypto!=PSA_SUCCESS){
        snprintf(reason,sizeof(reason),"crypto init failed: %d",(int)crypto);
        return begin_fail(err,err_len,reason);
    }
    s_hash=psa_hash_operation_init();
    crypto=psa_hash_setup(&s_hash,PSA_ALG_SHA_256);
    if(crypto!=PSA_SUCCESS){
        snprintf(reason,sizeof(reason),"sha256 init failed: %d",(int)crypto);
        return begin_fail(err,err_len,reason);
    }
    s_hash_open=true;s_partition=next;s_handle=0;s_draining=false;
    portENTER_CRITICAL(&s_lock);
    s_status.state=FW_UPDATE_PREPARING;s_status.received=0;s_status.total=size;s_status.percent=0;
    s_status.error[0]=0;memcpy(s_status.slot,slot,sizeof(s_status.slot));
    portEXIT_CRITICAL(&s_lock);
    ESP_LOGI(TAG,"preparing slot=%s offset=0x%lx bytes=%lu",slot,(unsigned long)next->address,(unsigned long)size);
    /* 整段前置擦除, 只按镜像大小擦, 槽变大不会让更新变慢。 */
    esp_err_t started=esp_ota_begin(next,size,&s_handle);
    if(started!=ESP_OK){
        /* esp_ota_begin 在擦除失败时已经把句柄写出来了 (esp_ota_ops.c 的
         * *out_handle = new_entry->handle 在擦除之前), 不 abort 会留下一条挂在
         * 链表上的更新记录。 */
        if(s_handle){esp_ota_abort(s_handle);s_handle=0;}
        if(s_hash_open){psa_hash_abort(&s_hash);s_hash_open=false;}
        snprintf(reason,sizeof(reason),"prepare failed: %s",esp_err_to_name(started));
        return begin_fail(err,err_len,reason);
    }
    /* 静默计时从"擦除结束、裸流即将开始"这一刻起算。擦除本身要十几秒, 若在它之前起算,
     * 主机刚看到 OK 就会被判 15 s 收不到字节 (真机上就是每次更新都立刻失败)。 */
    s_last_byte_us=esp_timer_get_time();
    return true;
}

/* 收满声明字节: esp_ota_end 校验镜像 → 比对 SHA-256 → 切启动槽。 */
static void finish_update(void){
    uint8_t digest[FW_UPDATE_SHA256_BYTES];size_t digest_len=0;
    psa_status_t hashed=psa_hash_finish(&s_hash,digest,sizeof(digest),&digest_len);
    if(hashed!=PSA_SUCCESS){
        psa_hash_abort(&s_hash);s_hash_open=false;
        abandon("sha256 finish failed: %d",(int)hashed);return;
    }
    s_hash_open=false;
    esp_err_t ended=s_handle?esp_ota_end(s_handle):ESP_ERR_INVALID_STATE;
    s_handle=0;
    if(ended!=ESP_OK){abandon("image validation failed: %s",esp_err_to_name(ended));return;}
    if(digest_len!=FW_UPDATE_SHA256_BYTES){abandon("sha256 length %u",(unsigned)digest_len);return;}
    char actual[FW_UPDATE_SHA256_HEX+1];
    for(unsigned k=0;k<FW_UPDATE_SHA256_BYTES;k++)snprintf(actual+k*2,3,"%02x",digest[k]);
    if(strcmp(actual,s_expected)){abandon("sha256 mismatch");return;}
    esp_err_t booted=esp_ota_set_boot_partition(s_partition);
    if(booted!=ESP_OK){abandon("boot select failed: %s",esp_err_to_name(booted));return;}
    portENTER_CRITICAL(&s_lock);
    s_status.state=FW_UPDATE_DONE;s_status.received=s_status.total;s_status.percent=100;
    fw_update_status_t done=s_status;
    portEXIT_CRITICAL(&s_lock);
    ESP_LOGI(TAG,"update complete slot=%s bytes=%lu sha256=%s",done.slot,
             (unsigned long)done.total,actual);
}

size_t fw_update_feed(const uint8_t *data,size_t len){
    if(!len){
        /* 读超时心跳 (只有 console task 这样调)。裸流里 15 s 没有一个字节即判失败。 */
        portENTER_CRITICAL(&s_lock);
        bool waiting=s_status.state==FW_UPDATE_PREPARING||s_status.state==FW_UPDATE_RECEIVING;
        portEXIT_CRITICAL(&s_lock);
        if(waiting&&esp_timer_get_time()-s_last_byte_us>=FW_UPDATE_SILENCE_US)
            abandon("receive timeout");
        return 0;
    }
    if(!data)return 0;
    portENTER_CRITICAL(&s_lock);
    fw_update_state_t state=s_status.state;
    uint32_t total=s_status.total,received=s_status.received;
    portEXIT_CRITICAL(&s_lock);
    /* 没有在接收或已经收完: 只吞掉, 不再计数。 */
    if(state==FW_UPDATE_IDLE||state==FW_UPDATE_DONE)return len;
    s_last_byte_us=esp_timer_get_time();
    if(state==FW_UPDATE_FAILED){
        if(s_draining){
            uint32_t counted=received+(uint32_t)len;
            if(counted>total)counted=total;
            status_progress(counted,total);
        }
        return len;
    }
    if(state==FW_UPDATE_PREPARING){
        portENTER_CRITICAL(&s_lock);s_status.state=FW_UPDATE_RECEIVING;portEXIT_CRITICAL(&s_lock);
    }
    size_t offset=0;
    while(offset<len&&received<total){
        size_t chunk=len-offset;
        if(chunk>FW_UPDATE_CHUNK_BYTES)chunk=FW_UPDATE_CHUNK_BYTES;
        if(chunk>total-received)chunk=total-received;
        esp_err_t written=esp_ota_write(s_handle,data+offset,chunk);
        if(written!=ESP_OK){abandon("write failed: %s",esp_err_to_name(written));return len;}
        psa_status_t hashed=psa_hash_update(&s_hash,data+offset,chunk);
        if(hashed!=PSA_SUCCESS){abandon("sha256 update failed: %d",(int)hashed);return len;}
        received+=(uint32_t)chunk;offset+=chunk;
        status_progress(received,total);
    }
    if(received>=total)finish_update();
    return len;
}
