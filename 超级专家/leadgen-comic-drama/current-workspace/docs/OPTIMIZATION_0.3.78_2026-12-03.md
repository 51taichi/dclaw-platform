# 0.3.78 交互卡补充输入模式

- 基线：EC 已激活 0.3.77，原故障会话的纯文字修改卡已续接并生成剧本 v2 候选；未触发 AIGC。
- 问题：0.3.77 给确认卡复制实时组件示例的 `supplement.answer_mode=choice`，页面允许只填文字提交，但运行时只允许明确选项确认。
- 修复：需求起点、素材补充和剧本/分镜修改详情卡使用 `choice`；其他单选卡使用 `note`，要求选项并可附备注。Host 建卡回执若改变补充输入模式则拒绝绑定。
- 合同依据：EC Support Plugin 1.18.63、Developer Pack 1.10.52 的实时组件目录与 `InteractionSupplement` Schema；无需修改平台或通用开发 Skill。
- 本地门槛：Linux Python 3.13 完整回归 268 项通过，DevKit 1.9.37 `validate` 返回 `valid`，两份 manifest 一致。发布仅交由“超级专家加密打包 (2)”处理；客户 E2E 独立验收。
