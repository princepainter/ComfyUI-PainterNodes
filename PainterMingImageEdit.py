import math

import torch
from typing_extensions import override

import comfy.model_management
import comfy.utils
import node_helpers
from comfy_api.latest import ComfyExtension, io


# Ming-Image latent: 16 通道 / 8 倍空间下采样（comfy.latent_formats.MingImage）
# 注意与 Qwen Image 2.1 的 64 通道 / 16 倍不同，latent 不能混用
LATENT_CHANNELS = 16
LATENT_SCALE = 8
# VAE 8 倍下采样 + NextDiT patch_size=2，所以所有尺寸都对齐到 16 的倍数
ALIGN = 16


def _align16(value):
    return max(ALIGN, round(value / ALIGN) * ALIGN)


def _zero_out(conditioning):
    """负向条件：文本 embedding 与其派生的 direct_context 置零，其余附加项（reference_latents 等）原样保留。

    Ming 的文本编码器除主输出外还返回 direct_context（直读的 VLM 上下文），它同样编码的是这段文本，
    要跟着一起零化，负向分支与正向分支的序列结构才完全一致，CFG 的差异只落在文本上。
    """
    out = []
    for t in conditioning:
        d = t[1].copy()
        for key in ("pooled_output", "direct_context"):
            value = d.get(key, None)
            if value is not None:
                d[key] = torch.zeros_like(value)
        out.append([torch.zeros_like(t[0]), d])
    return out


class PainterMingImageEdit(io.ComfyNode):
    """Ming-Image 编辑节点。

    一次输出 positive / negative / latent：
    - 参考图缩放一次、两路复用：视觉塔拿白底合成后的 RGB，VAE 拿原图（保留 alpha）
    - 所有参考图等比缩放到与输出画布同量级的面积（16 对齐、绝不裁剪），
      因此竖屏参考图也能输出横屏画布而不会丢内容（裁切会让模型认不出参考对象）
    - 输出尺寸由 width / height 独立控制，与参考图比例无关
    - 负向条件由正向条件零化得到，无需负向提示词输入
    - 与官方 TextEncodeMingImageEdit 一致：参考图同时经视觉塔（文本条件内的图像 token）
      与 VAE（reference_latents 拼进 DiT）两路送入模型
    """

    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="PainterMingImageEdit",
            display_name="Painter Ming Image Edit",
            category="advanced/conditioning",
            description=(
                "Ming-Image 编辑条件节点：输出 positive / negative / latent。"
                "参考图同时供文本编码器的视觉塔与 VAE 使用，负向条件由正向条件零化得到，"
                "无需输入负向提示词。输出尺寸由 width / height 精确控制（16 倍数对齐）。"
            ),
            inputs=[
                io.Clip.Input("clip"),
                io.Vae.Input(
                    "vae",
                    tooltip="Ming-Image 专用 VAE（16 通道 / 8 倍下采样，与 Qwen Image 2.1 的 64 通道 / 16 倍不通用）。"
                            "参考图会以 clean frame 形式拼进 DiT，编辑保真度最高。",
                ),
                io.String.Input("prompt", multiline=True, dynamic_prompts=True),
                io.Autogrow.Input(
                    "images",
                    template=io.Autogrow.TemplateNames(
                        io.Image.Input("image"),
                        names=[f"image_{i}" for i in range(1, 9)],
                        min=0,
                    ),
                    tooltip="参考图，最多 8 张。每张都等比缩放到与输出画布同量级的面积，绝不裁剪（裁掉内容模型就认不出参考对象了），"
                            "所以竖屏参考图也能输出横屏画面。每张图只取第 1 帧。",
                ),
                io.Int.Input(
                    "width", default=1024, min=16, max=4096, step=16,
                    tooltip="输出宽度，必须是 16 的倍数（VAE 8 倍下采样 + DiT patch 2，非 16 倍数会被 padding 扰动像素对齐）。"
                            "与参考图比例无关：参考图只等比缩放、不裁剪。",
                ),
                io.Int.Input(
                    "height", default=1024, min=16, max=4096, step=16,
                    tooltip="输出高度，必须是 16 的倍数。与参考图比例无关：参考图只等比缩放、不裁剪。",
                ),
                io.Int.Input("batch_size", default=1, min=1, max=64),
            ],
            outputs=[
                io.Conditioning.Output(display_name="positive"),
                io.Conditioning.Output(display_name="negative"),
                io.Latent.Output(
                    display_name="latent",
                    tooltip="width x height / 8 的空白 latent（16 通道），与参考图网格对齐，直接接采样器，不要换成别的尺寸。",
                ),
            ],
        )

    @classmethod
    def execute(cls, clip, vae, prompt="", images=None, width=1024, height=1024, batch_size=1) -> io.NodeOutput:
        images = images or {}
        ref_latents = []
        images_vl = []

        def _order(name):
            try:
                return int(name.rsplit("_", 1)[-1])
            except (ValueError, IndexError):
                return 0

        names = [n for n in sorted(images, key=_order) if images[n] is not None]

        target_w = _align16(width) if width > 0 else 0
        target_h = _align16(height) if height > 0 else 0
        area = 0

        for i, name in enumerate(names):
            image = images[name][:1]  # 每张参考图只取第 1 帧
            samples = image.movedim(-1, 1)
            src_w, src_h = samples.shape[3], samples.shape[2]

            if i == 0:
                # width / height 没给值时跟随第 1 张参考图的尺寸
                if target_w <= 0 or target_h <= 0:
                    target_w, target_h = _align16(src_w), _align16(src_h)
                area = target_w * target_h

            # 所有参考图一视同仁：等比缩放到与输出画布同量级的面积，绝不裁剪（裁掉内容模型就认不出来了）。
            ratio = src_w / src_h
            ref_w = _align16(math.sqrt(area * ratio))
            ref_h = _align16(math.sqrt(area / ratio))

            if (ref_w, ref_h) == (src_w, src_h):
                s = image
            else:
                s = comfy.utils.common_upscale(samples, ref_w, ref_h, "lanczos", "disabled").movedim(1, -1)

            rgb = s[:, :, :, :3]
            if s.shape[-1] > 3:
                # 视觉塔看白底合成后的图，alpha 信息由 VAE 那一路保留
                alpha = s[:, :, :, 3:]
                rgb = rgb * alpha + (1.0 - alpha)
            images_vl.append(rgb)
            if vae is not None:
                ref_latents.append(vae.encode(s))

        if target_w <= 0 or target_h <= 0:
            target_w, target_h = 1024, 1024

        # Ming 的文本编码器没有 keep_vision 一说：图像 token 始终留在文本条件里，
        # 接了 VAE 后 reference_latents 再作为 clean frames 额外拼进 DiT（与官方节点行为一致）。
        # 视觉塔内部会把任意尺寸的图 smart_resize 到固定 token 预算，这里无需再手动缩视觉路。
        positive = clip.encode_from_tokens_scheduled(
            clip.tokenize(prompt, images=images_vl)
        )
        negative = _zero_out(positive)

        if len(ref_latents) > 0:
            positive = node_helpers.conditioning_set_values(positive, {"reference_latents": ref_latents}, append=True)
            negative = node_helpers.conditioning_set_values(negative, {"reference_latents": ref_latents}, append=True)

        # 4 维空白 latent 即可，采样时 comfy.sample 会按 MingImage(latent_dimensions=3) 自动补出 frame 轴
        latent = torch.zeros(
            [batch_size, LATENT_CHANNELS, target_h // LATENT_SCALE, target_w // LATENT_SCALE],
            device=comfy.model_management.intermediate_device(),
        )
        return io.NodeOutput(positive, negative, {"samples": latent})


class PainterMingExtension(ComfyExtension):
    @override
    async def get_node_list(self) -> list[type[io.ComfyNode]]:
        return [
            PainterMingImageEdit,
        ]


async def comfy_entrypoint() -> PainterMingExtension:
    return PainterMingExtension()


NODE_CLASS_MAPPINGS = {
    "PainterMingImageEdit": PainterMingImageEdit
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "PainterMingImageEdit": "Painter Ming Image Edit"
}
