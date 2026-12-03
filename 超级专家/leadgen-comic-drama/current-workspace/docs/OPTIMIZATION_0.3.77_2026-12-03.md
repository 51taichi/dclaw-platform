# 0.3.77 本地合同适配检查点

- 目标：同一 `leadgen_comic_drama` 身份更新；0.3.76 为现役回滚基线，旧会话状态不重置。签名沿用 EC 当前活动版的 `deepmega-luyu-release-v2`；历史漫剧 signer 不作为本次签名输入。
- 标准与方法：开发标准 2.73，工作区开发 Skill 1.9.22，Developer Pack 1.10.52，DevKit 1.9.37。
- 交互：显式声明 `capability.stage.enter/1` 与 `agent.execute` v2；每张新交互卡使用实时交互说明书、一次模型候选和详细组件 Schema。无效建议用同轮文字问题回退；不可信创建回执不绑定卡片。
- 制作：AIGC 与本地助手模型调用只注入当前能力阶段说明书；直接素材本地化与拼接动作先进入对应阶段。原剧本、分镜、素材任务和本地合成业务规则保持原范围。
- 清理：移除已无调用方的纯文本业务首轮、第二轮卡片草案及其重试辅助函数；随包交互参考文档同步到新合同。
- 本地验证：Linux Python 3.13 容器 `unittest discover -s tests -q`，267 项通过；DevKit 1.9.37 `validate --source agent --manifest manifest.template.json` 返回 `valid`。测试覆盖单次候选、无效建议文字回退、Schema 拒绝、可信建卡回执、纯文字起点卡续接、修改卡仅填补充说明生成新版、确认卡不能凭补充说明确认、分镜、AIGC 和本地任务调用路径。
- 发布状态：`source_complete=true`；`sealed=false`、`uploaded=false`、`granted=false`、`active=false`、`e2e_verified=false`。密封、验签、EC 上传及激活交给“超级专家加密打包 (2)”；不得将本地验证称为客户 E2E。
- 前置核对：EC Support Plugin 必须包含提交 `bc976a0f` 对 AgentScope 2 system 消息的兼容修复。打包会话在激活前读取 EC 实际插件版本及该修复状态；不满足时暂停专家激活并返回平台镜像更新需求。
