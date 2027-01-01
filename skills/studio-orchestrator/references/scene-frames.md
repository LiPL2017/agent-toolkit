# 场景定帧与多机位制作

广告和剧情短片需要同场景多镜头、风格迁移或局部修订时使用。普通单图沿用原流程。模型分工来自敦煌天宫的制作试验，其他风格先试一个镜头。遵守现有提案、预算、审核和重试流程。

## 先确定美术基准

1. 美术指导与视觉分析师建立该场景的 visual_profile_ 节。将色彩、材质、光照分别写入 color、material、lighting 三条必检规则，使用 preserve、replace 或 exclude。指令写可观察的目标，exclude 写要排除的现象。原图只用于看风格时，不锁定其构图或角色。换机位的构图要求写在镜头自身 prompt。
2. 把创作类比写在 prompt，注明迁移范围。例如“借用景泰蓝的饱和釉色和金属丝反光，保持建筑的巨大尺度”。观察证据仍写入方案。编译器按维度追加规则，避免重复粘贴。定帧采用文字生成，风格原图留作分析与审核。
3. 在 keyframe_production 阶段先用 compile --units sky 单独制作 GPT 定帧。沿用该领域的完整单元结构，下例仅展示关键字段。所有示例中的来源 ID 都要先登记，所有方案来源都须加入 references。

```json
{
  "id": "sky",
  "dependencies": {"global_sections": ["visual_profile_sky"], "references": ["palace"]},
  "spec_pro": {
    "capability": "scene_frame",
    "scene_task": {"kind": "frame"},
    "prompt": "仰拍通天玉阶，盘龙柱采用巨型景泰蓝工艺，保留建筑尺度。"
  }
}
```

审核并锁定定帧后再编译衍生镜头。定帧可以直接作为一个正式镜头使用。只作基准的定帧不进入剪辑。不得用上一张衍生图替代原始基准。

## 再按镜头分配图片

```json
{
  "id": "sky_reverse",
  "dependencies": {"global_sections": ["visual_profile_sky"], "references": ["palace", "blocking"]},
  "depends_on": [{"unit_id": "sky", "artifact_id": "primary"}],
  "spec_pro": {
    "capability": "scene_variation",
    "scene_task": {
      "kind": "derive",
      "frame": "sky",
      "references": {"style": "palace", "layout": "blocking"}
    },
    "prompt": "从阶梯顶端俯拍，仙人向镜头走来。"
  }
}
```

- derive 换机位，edit 仅修改指定细节，transfer 保留布局并迁移风格，后者须提供 style。只有定帧时省略 scene_task.references。若产物编号不是 primary，同时调整 scene_task.artifact 和 depends_on。
- 第一张固定为锁定定帧。随后按 style、layout、character、prop 顺序传入显式指定的图片，用途依次为风格、空间、角色、道具。风格图须由规则实际采用。不要手填 inputs。单纯登记 dependencies 不发送图片。后期品牌图不可用作生图输入。
- 先试一个衍生镜头。对照原图、定帧和实际产物填写 visual_checks，尤其核对暗部色相、局部金属反射和云层逆光。另在原质检报告加入以下两项，证据须来自实际画面。

```json
{
  "scene_checks": {
    "identity": {"matched": true, "evidence": "蓝釉龙柱和折返玉阶均保留"},
    "shot": {"matched": false, "evidence": "仍然仰拍", "fix": "从阶顶向下看，保留龙柱和受光面"}
  }
}
```

任一项不满足时 passed 设为 false。仅光影漂移时可用定帧和原始风格图重做，保留已达标的构图要求。重复偏差时停止同义扩写，改用构图底稿或重审定帧。看不到图片时转人工。通过后再批量展开。

## 执行方式

新建影视项目默认通过 direct_model 的 host_native 清单交接。按 host_delegation.json 中的 requested_tool、reference_inputs 顺序和完整 prompt 操作，再登记真实结果。清单指定目标工具，不自动登录或调用网页。缺少指定工具时说明缺口，不得虚报模型或静默切换。

接口执行时在项目 engine_profiles 中分别配置 scene_frame 的 openai_compatible 和 scene_variation 的 gemini_image，execution_mode 设为 http_api，各自指定账号可用的图像 model，密钥沿用环境变量。保持不同执行模式分批，费用授权分别核对。旧项目按需通过项目提案合并领域默认的这两项配置，并补充关键帧阶段 supported_capabilities，保留其余配置。显式覆盖全部适配器的项目须将这两项恢复为 direct_model。原 single_image_edit 继续只接受单图。
