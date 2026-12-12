# 内屏恢复剩余验证

## Why

用户已在日用仅外屏。正常路径已有实证，但稳定期主控失效曾出现黑屏，慢启动外屏在暂停唤醒后仍可能卡在退出。需要区分实际使用、软件读回和完整故障验收，避免重复打扰用户。

## What Changes

- 承接 `fix-internal-display-recovery` 原 4.2、4.4（含 App 5.5）未通过部分。沿用[共享清单](../../../docs/internal-display-recovery-acceptance.md)，保留原判、未验项及已耗额度。
- 优先离线定位退出读回与控制进程身份问题。只补缺失证据，禁止凭双屏读回推定画面可用。现场操作另行授权。
- 允许日用。完整验收结论仍须有对应证据。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `internal-display-recovery`：补充暂停唤醒与退出分段核验及共享故障证据的判定条件。

## Impact

涉及 App 退出核验、原生会话、验收执行器及共享记录。移交不会启动测试、重置额度或改变运行时保护。
