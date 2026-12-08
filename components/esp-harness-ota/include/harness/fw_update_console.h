#pragma once
#include "fw_update.h"
#include "harness/console_protocol.h"

/* 单 console task 的共享 USB OTA 协议; 不创建串口读取者。
 * prepare 在擦除前申请平台资源, 拒绝时填 err; show 在前置擦除前通知呈现层。
 * hide 仅 begin 失败时撤下呈现层; 流传输失败由呈现层按共享状态处理。
 * finished 在 begin 失败或流完成/失败时调用一次; 成功必须维持资源至重启。
 * 钩子只排队 UI 命令或短暂取得平台锁, 不直接调用 LVGL。 */
typedef struct {
    bool (*prepare)(char *err,size_t err_len);
    void (*show)(void);
    void (*hide)(void);
    void (*finished)(bool success);
} fw_update_console_hooks_t;

const char *fw_update_state_name(fw_update_state_t state);
/* 既有命令表可引用这两个 handler, 再 configure 保持命令顺序/help。 */
int fw_update_console_command(const console_args_t *args);
int fw_update_console_status_command(const console_args_t *args);
void fw_update_console_configure(const fw_update_console_hooks_t *callbacks);
/* 新消费者直接注册 ota/?ota 以及回调。启动 console task 前调用。 */
void fw_update_console_register(const fw_update_console_hooks_t *callbacks);
