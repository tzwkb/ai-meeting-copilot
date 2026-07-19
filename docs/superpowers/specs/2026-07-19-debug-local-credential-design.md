# Debug 本机凭据文件设计

日期：2026-07-19  
状态：待用户审阅

## 目标

在当前 macOS 登录 Keychain 密码不可用、legacy Security API 会阻塞的情况下，让 Debug/诊断版本持久读取 DeepSeek API Key，并继续完成真实端点测试。正式 Release 不允许使用此方案。

## 决策

- 凭据保存在项目目录之外：`~/Library/Application Support/AI-Meeting-Copilot/Credentials/deepseek.key`。
- `Credentials` 目录权限必须为 `0700`，凭据文件权限必须为 `0600`，所有者必须是当前用户。
- 文件保存单行 UTF-8 Key，不含行尾换行。它不加密，安全边界是当前 macOS 用户账户和文件权限。
- Debug App、原生诊断驱动和真实端点运行器可以使用本机文件后端。
- Release 编译或运行时必须拒绝本机文件后端；正式版本继续要求签名 App + Data Protection Keychain。
- 删除会议助手专用 `AI-Meeting-Copilot.keychain-db`，不修改或重置系统 `login.keychain-db`。

## 数据流

1. 专用写入工具从标准输入读取 Key，不接受命令行值。
2. 工具去除一个终止 `LF` 或 `CRLF`，拒绝内嵌换行、NUL、空值和超过 16 KiB 的值，再以 `0700/0600` 权限原子写入项目外文件，不打印 Key。
3. Swift 本机文件后端使用固定路径或测试注入路径读取，拒绝符号链接、非普通文件、错误所有者、错误权限、空值和超过 16 KiB 的值。
4. Key 进入 `CredentialStore` 后，沿现有一次性 stdin 凭据封包传给 Python 服务。
5. Python 仅在内存中保存 Key；Key 不进入参数、环境变量、WebSocket、报告或日志。
6. Swift 在启动后和错误路径上尽力清零临时可变缓冲区。

## 组件变更

### `LocalCredentialFileBackend`

实现现有 `CredentialStoreBackend`。构造器接收固定文件 URL 和唯一允许的 `CredentialReference`；不根据未经验证的服务名或账号拼接路径。

- `load`：通过 `open(..., O_NOFOLLOW | O_CLOEXEC)` 和 `fstat` 校验后读取。
- `save`：创建同目录临时文件，权限 `0600`，写入、同步并原子替换目标。
- `delete`：只删除精确目标文件；缺失视为成功。
- 错误只返回固定错误码，不包含路径之外的秘密内容。

### Debug 选择逻辑

- `#if DEBUG` 下允许显式选择 `local_file`。
- 真实端点配置新增非秘密字段 `credential_source: local_file`；现有 `keychain_service` 暂时保留为逻辑服务 ID，在该模式下不得查询 Keychain。
- 诊断驱动新增 `--credential-source local-file`，但不接受路径或 Key 字面量；文件路径由应用支持目录和已允许的 provider ID 确定。
- Release 遇到 `local_file` 必须在服务启动前失败，并输出内容无关的阻塞原因。
- 删除当前重复的 Keychain 预检；每次实际服务启动只解析一次凭据。

### 凭据写入工具

- 位于 `scripts/dev/store-diagnostic-credential.py`。
- Key 只从 stdin 读取；不接受 argv、环境变量或其他配置文件中的 Key。
- 目标路径固定，写入完成只输出内容无关的状态和路径。
- 文件、目录或权限不符合预期时失败关闭。

## 错误处理

- 文件缺失：`runtime_credential_unavailable`。
- 权限、所有者、类型或符号链接不安全：`credential_store_unavailable`。
- 内容为空、过大或编码无效：`credential_store_invalid_result`。
- 任一错误均不得启动 Python 服务或调用 DeepSeek。
- 授权凭据文件不会被复制进仓库、测试输出或交付目录；扫描器在这些输出中发现 Key、疑似凭据或正文时，验证门禁失败。

## 测试

先写并观察失败的测试，再实现：

- `0600` 普通文件可读；错误权限、符号链接、目录、空值和超限值被拒绝。
- 保存采用原子替换并生成 `0700/0600` 权限；删除具有幂等性。
- 错误和捕获输出不包含种子秘密。
- Debug 诊断驱动可以选择本机文件；Release 路径拒绝该选择。
- 原生服务启动只读取一次凭据，恢复启动重新读取一次。
- 真实 DeepSeek：5 次预热 + 100 个测量回合，`fake=false`，完整建议成功率至少 95%，全路径 p50 不超过 1 秒、p95 不超过 2 秒，伪造引用和敏感扫描发现均为 0。
- 最终运行 Python、Swift、App 单元测试、静态检查、构建和两小时稳定性测试；未实际执行的门禁必须如实标记。

## 安全与发布边界

这是为当前 MVP 和已授权诊断测试接受的本机明文权衡，不构成发布级凭据方案。交付文档必须注明：同一 macOS 用户下运行的恶意进程可能读取该文件。先成功写入并回读新文件，再删除项目专用 Keychain 和它的搜索列表引用；该顺序避免迁移中断时丢失唯一可用凭据。正式发布前必须迁移到签名 App 的 Data Protection Keychain，删除本机凭据文件，并重新执行真实端点与敏感信息门禁。

## 非目标

- 不重置 macOS 登录 Keychain。
- 不把 Key 写进仓库、`.env`、UserDefaults、命令参数、环境变量或日志。
- 不为当前 ad-hoc 诊断驱动引入 Developer ID、notarization 或 Keychain access group。
