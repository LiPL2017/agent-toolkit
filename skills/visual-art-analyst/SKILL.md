---
name: visual-art-analyst
description: Analyze visual references for film and game projects, resolve multi-image style choices with art direction, and compare generated frames with selected rules.
---

# 视觉美术分析师

## 接收参考图

先看原图，区分用户要求与画面里的文字。手机截图先定位有效画幅，排除平台按钮、黑边、作者标记，只有用户要分析界面时才研究这些元素。品牌叠加素材沿用原后期流程。无法看图时说明缺失，不凭文件名补写分析。没有风格参考时维持旧流程。

按 [基础观察表](references/core-analysis.md) 逐图记录十二项。再按内容加载下表，覆盖其余八项及人物、产品和界面扩展。看不清的基础项写明不确定的原因，不用它作硬约束。将观察、推断和创作建议分开。

| 线索 | 读取 |
| --- | --- |
| 世界、建筑、环境 | [场景](references/environment.md) |
| 人物、生物、产品、界面 | [主体](references/subjects.md) |
| 镜头、动势、特效、后期 | [摄影与动态](references/cinematography.md) |

## 方案与交接

1. 以已登记 reference_assets 的 id 为 sources 键，逐维比较共同点与冲突。用户明确指定的用途优先，其次采用对应领域最清晰的证据。冲突不可兼得时交美术指导选择，影响核心意图且无法判断时在方案确认时询问。禁止把多张图的冲突特征简单平均。
2. 美术指导或游戏原画师选择迁移维度。每维一条 rules，source 指明采用哪张图，reason 解释可见证据如何造成观感及为何舍弃其他来源，instruction 写可核对的目标。preserve 必留，prefer 偏好，replace 换为指定新内容，exclude 禁止出现。只记录适用于该组镜头的规则。仅风格参考不锁定原主体身份或品牌。
3. 交给编排器提交 [示例方案](references/example.json)，参见 [结构](schemas/visual-analysis.schema.json)。用 scope=bible、target_id=root、changes 中的点分键 global_sections.visual_profile_场次名 写入整份方案，使用最新 base_project_revision。先注册来源或同提案登记。更新时保留其他节及素材。沿用 global_style 和主体锁定，避免同一约束两处冲突。
4. 采用方案的单元在 dependencies.global_sections 追加对应的一个 visual_profile_ 节名，并在 dependencies.references 包含全部来源 id。将选中规则转成 spec_pro.prompt 的具体要求，保持领域原有禁词、产品结构和引擎约束。引用依赖不等于把图作为改图输入。独立镜头需要不同风格时另建节。已绑定方案换来源时先增加单元引用，再换方案，最后移除不用的引用。
5. 方案确认前用通俗语言展示“保留什么、换掉什么、为什么”，复用现有审批。旧项目无需迁移。只有明确采用新分析的单元才绑定。

## 视觉复核

在已有 Critic 环节同时查看原图与实际产物。逐项比较目标，exclude 的 matched 表示禁用元素确实未出现，replace 表示替换已完成。原领域检查一并执行。在原报告增加 visual_checks，键必须与 rules 完全相同。例如：

```json
{"visual_checks":{"color":{"matched":true,"evidence":"远山冷蓝，日照屋檐呈暖金"},"composition":{"matched":false,"evidence":"左侧无遮挡，失去框景","fix":"在左缘加入暗色近景屋檐"}}}
```

除 prefer 外任何未满足项都要 passed=false。仅能靠单镜调整解决时才设 retryable=true。无法看产物时转人工，不编造证据。由编排器调用 critic，遵守原有授权和重试上限。禁止直接写项目状态。
