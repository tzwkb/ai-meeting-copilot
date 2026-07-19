# 本机 Debug App 直接启动设计

日期：2026-07-19

## 目标

- 在当前 Mac 上直接双击交付目录中的 `MeetingCopilot-Debug.app`，即可启动界面并在开始会议时启动本地 Python 服务。
- 交付目录继续只保留一个 `.app`。
- 清除 Spotlight 和 LaunchServices 中由 Xcode 构建缓存造成的重复 MeetingCopilot 图标。
- Release 仍只接受内置且 `final_validated` 的服务，不允许读取本机源码路径。

## 根因

Debug App 当前只从进程环境变量 `AI_MEETING_COPILOT_REPOSITORY_ROOT` 获取源码根目录。`启动会议助手.command` 会注入该变量，Finder 双击不会。变量缺失时，App 尝试启动尚未打包的内置服务，因此只能显示界面，无法启动会议运行时。

系统当前索引的四个相关 App 分别是一个交付 App、两个 DerivedData 中的 MeetingCopilot 构建产物，以及一个 UI 测试 Runner。它们是历次构建缓存，不是四套产品。

## 运行时定位

新增一个仅供 App 使用的运行时定位器，解析顺序为：

1. Debug 进程环境变量中的显式源码根目录；
2. Debug App `Info.plist` 中的 `AIMeetingCopilotDebugRepositoryRootV1` 本机源码根目录键；
3. App 内置服务。

环境变量用于开发和测试，优先级最高。本地打包脚本在复制 Debug App 后将规范化的绝对路径写入第二项，并重新执行 ad-hoc 签名。源码根目录不是凭据，可以存在于本机 Debug 交付包中，但不得写入 Release 包。

只要前两项提供了非空路径，就必须通过现有 `ServiceLaunchSpec.source` 校验绝对路径、虚拟环境 Python 和 Debug runtime profile。配置陈旧或非法时直接报告启动错误，不静默切换到其他源码目录。两项均不存在时才尝试内置服务。

Release 编译中不读取环境变量或 `Info.plist` 的本机键，始终调用现有内置服务路径。因此本次改动不会把源码启动能力带入 Release。

## 本地打包

提供一个可重复执行的本地 Debug 打包脚本，输入为构建产物、仓库根目录和交付目录。脚本负责：

1. 验证源码根目录、Debug Python 和 runtime profile；
2. 将构建产物复制为唯一的 `MeetingCopilot-Debug.app`；
3. 在复制品的 `Info.plist` 写入版本化的本机源码根目录键；
4. 对修改后的 App 重新执行 ad-hoc 签名并严格校验；
5. 运行敏感信息扫描并确认交付目录只有一个 `.app`。

脚本不读取、复制或打印 API Key。现有 `.command` 可以保留为诊断入口，但不再是正常启动的必要条件。

## 重复 App 清理

保留唯一交付 App。关闭从缓存路径启动的实例后，定向注销以下缓存中的三个 App，再将两个 DerivedData 根目录整体移入一个唯一的废纸篓备份目录：

- `Documents/Codex/2026-07-17/wo/work/DerivedData-ui-interaction-review`
- `~/Library/Developer/Xcode/DerivedData/MeetingCopilot-bpnhfnhghivjqmhelzpkopnhnawr`

随后定向注销 LaunchServices 中其余历次 MeetingCopilot 测试构建路径，并重新注册交付 App。不会使用全局 `lsregister -kill`，因此不重置其他应用的默认打开方式。`/private/tmp` 中未被 Spotlight 索引的临时构建不作为本次磁盘清理范围，只做定向注销。

## 错误处理

- 本机源码键缺失：Debug 回退到内置服务并沿用现有缺失错误。
- 本机源码路径非法或运行时文件缺失：启动失败并保留现有标准化错误，不搜索其他目录。
- 写入配置、签名或扫描失败：不替换当前可用交付 App；旧 App 先移动到可恢复备份位置。
- LaunchServices 定向注销失败：保留缓存目录并报告具体路径，不执行全局重建。

## 测试与验收

- 单元测试先证明无环境变量时旧实现无法选择 App 内配置。
- 环境变量优先于 App 内配置。
- 无环境变量时使用 App 内配置。
- 非法或陈旧的配置拒绝启动。
- 两项均无时回退内置服务。
- Release 构建不包含本机源码路径选择逻辑。
- 打包脚本测试验证唯一 App、配置键、重新签名和零敏感信息发现。
- 完整 Swift Package、App 单元测试、Debug/Release 构建及 UI 回归通过。
- 终止现有实例后，不使用 `.command`，通过 Finder/LaunchServices 直接打开 App；确认进程没有外部注入环境仍能解析源码根目录并启动服务。
- Spotlight 最终只索引交付 App；Computer Use 的应用列表不再显示四个 MeetingCopilot 条目。

## 非目标

- 不在本次将 Python 服务和模型完整打入正式 App。
- 不建立 Developer ID 签名、公证或跨机器发行流程。
- 不清空整个 LaunchServices 数据库。
- 不删除用户知识库、会议纪要、凭据或项目源码。
