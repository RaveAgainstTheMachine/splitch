import type { MediaKind } from "../../types";

export const IMAGE_PRESETS = [
  { label: "1:1", width: 1024, height: 1024 },
  { label: "16:9", width: 1344, height: 768 },
  { label: "9:16", width: 768, height: 1344 },
  { label: "4:3", width: 1152, height: 896 },
  { label: "3:2", width: 1216, height: 832 },
  { label: "512", width: 512, height: 512 }
] as const;

export const VIDEO_PRESETS = [
  { label: "16:9", width: 832, height: 480 },
  { label: "3:2", width: 768, height: 512 },
  { label: "1:1", width: 512, height: 512 },
  { label: "9:16", width: 480, height: 832 }
] as const;

export interface StarterMediaBundle {
  id: string;
  kind: MediaKind;
  label: string;
  hint: string;
  files: Array<{ repo_id: string; filename: string }>;
}

export const STARTER_MEDIA_BUNDLES: readonly StarterMediaBundle[] = [
  {
    id: "z-image-turbo",
    kind: "image",
    label: "Z-Image-Turbo (Q4)",
    hint: "~7.5 GB · 4–8 steps · Apache-2.0",
    files: [
      { repo_id: "unsloth/Z-Image-Turbo-GGUF", filename: "z-image-turbo-Q4_K_M.gguf" },
      { repo_id: "unsloth/Qwen3-4B-GGUF", filename: "Qwen3-4B-Q4_K_M.gguf" },
      { repo_id: "Comfy-Org/z_image_turbo", filename: "split_files/vae/ae.safetensors" }
    ]
  },
  {
    id: "flux-schnell",
    kind: "image",
    label: "FLUX.1-schnell (Q4)",
    hint: "~10 GB · 4 steps · Apache-2.0",
    files: [
      { repo_id: "city96/FLUX.1-schnell-gguf", filename: "flux1-schnell-Q4_K_S.gguf" },
      { repo_id: "city96/t5-v1_1-xxl-encoder-gguf", filename: "t5-v1_1-xxl-encoder-Q4_K_M.gguf" },
      { repo_id: "comfyanonymous/flux_text_encoders", filename: "clip_l.safetensors" },
      { repo_id: "Comfy-Org/z_image_turbo", filename: "split_files/vae/ae.safetensors" }
    ]
  },
  {
    id: "sdxl-turbo",
    kind: "image",
    label: "SDXL Turbo FP16",
    hint: "6.9 GB · single file · 4 steps",
    files: [
      { repo_id: "stabilityai/sdxl-turbo", filename: "sd_xl_turbo_1.0_fp16.safetensors" }
    ]
  },
  {
    id: "wan21-1.3b",
    kind: "video",
    label: "Wan 2.1 T2V 1.3B",
    hint: "~9.8 GB · fast 480p video",
    files: [
      {
        repo_id: "Comfy-Org/Wan_2.1_ComfyUI_repackaged",
        filename: "split_files/diffusion_models/wan2.1_t2v_1.3B_bf16.safetensors"
      },
      {
        repo_id: "Comfy-Org/Wan_2.1_ComfyUI_repackaged",
        filename: "split_files/text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors"
      },
      {
        repo_id: "Comfy-Org/Wan_2.1_ComfyUI_repackaged",
        filename: "split_files/vae/wan_2.1_vae.safetensors"
      }
    ]
  },
  {
    id: "wan21-14b",
    kind: "video",
    label: "Wan 2.1 T2V 14B (Q4)",
    hint: "~16.5 GB · 24 GB VRAM",
    files: [
      { repo_id: "city96/Wan2.1-T2V-14B-gguf", filename: "wan2.1-t2v-14b-Q4_K_M.gguf" },
      {
        repo_id: "Comfy-Org/Wan_2.1_ComfyUI_repackaged",
        filename: "split_files/text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors"
      },
      {
        repo_id: "Comfy-Org/Wan_2.1_ComfyUI_repackaged",
        filename: "split_files/vae/wan_2.1_vae.safetensors"
      }
    ]
  }
];

export function fileBasename(path: string): string {
  return path.split("/").pop() ?? path;
}

export function fmtDuration(ms: number | null): string {
  if (ms === null) return "—";
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms)}ms`;
}
