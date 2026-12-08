#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* 设备端更新 (OTA): 主机经控制台把 app 镜像推进另一个 app 槽。
 *
 * 状态机只有 console task 写 (begin/feed 都由它调用, 一次只有一个裸流);
 * status 任意任务可读, 内部用自旋锁发布一份副本。写 flash 和算 SHA-256 都在锁外。
 * 线协议、分区表与画面见 docs/specs/2026-10-03-device-ota-update-screen.md。 */

typedef enum { FW_UPDATE_IDLE=0, FW_UPDATE_PREPARING, FW_UPDATE_RECEIVING,
               FW_UPDATE_DONE, FW_UPDATE_FAILED } fw_update_state_t;

typedef struct { fw_update_state_t state; uint32_t received, total;
                 int percent; char slot[17]; char error[64]; } fw_update_status_t;

/* 准备一次更新: 校验参数、选目标槽、整段前置擦除 (按镜像大小, 秒级阻塞)。
 * 目标槽取 esp_ota_get_next_update_partition(NULL); 它为空或等于正在运行的分区时
 * 回 "no update slot" (v2/safe 的单 app 表没有 OTA 能力)。
 * 失败返回 false 并写 err, 状态发布为 FAILED, 不切换启动槽。 */
bool fw_update_begin(uint32_t size, const char *sha256_hex, char *err, size_t err_len);
/* 裸流数据。len==0 表示本次读超时 (一个字节都没到), 由它做静默超时判定。
 * 返回吃掉的字节数; 失败后仍然吃掉 (丢弃) 剩余声明字节, 只是不再写 flash。 */
size_t fw_update_feed(const uint8_t *data, size_t len);
/* 任意任务可读的状态副本; 还没开始过更新时 slot 报下一个可写槽。 */
void fw_update_status(fw_update_status_t *out);

/* 另一个可写 app 槽的容量; 单槽或无槽返回 0。不会修改分区/启动状态。 */
uint32_t fw_update_capacity(void);
