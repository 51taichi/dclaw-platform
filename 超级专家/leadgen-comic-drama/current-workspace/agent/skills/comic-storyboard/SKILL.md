---
name: comic-storyboard
description: Split a saved script into shots with visible continuity and generation briefs.
---

# 分镜规则

先从剧本抽取按时间排列的动作节拍，再确定镜头数量。每镜只承担一个主要叙事职责，写明镜头开始和结束时人物、道具与空间的可见状态；下一镜的起点必须能接住上一镜的终点。景别、机位和运动服务于观众需要看清的动作或立场变化，避免只堆画风形容词。

每镜保留稳定 shot、scene、character、prop ID、时长、对白与声音。逐镜生成要求包含主体、场景、动作、构图运镜、起止状态和负向约束；只引用真实已取得的素材，不推测模型私有参数。镜头表覆盖剧本关键因果，人物服装与道具位置保持连续。

方法参考：[Drama Skills storyboard](https://github.com/zenstory-ai/drama-skills) 与 [Seedance 2.0 Skill OS](https://github.com/Emily2040/seedance-2.0) 的镜头职责和导演判断（均为 MIT）；本规则为本专家重新编写。
