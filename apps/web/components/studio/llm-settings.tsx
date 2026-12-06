"use client";

import { useEffect, useMemo, useState } from "react";
import { CheckCircle2, KeyRound, LoaderCircle, Settings2, TriangleAlert, X } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { api, type RuntimeSettings, type RuntimeSettingsPayload } from "@/lib/api";
import { useDialogA11y } from "@/lib/use-dialog-a11y";

type LlmSettingsProps = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSaved?: () => void;
};

type SettingsKind = "text" | "image" | "video";

const defaults = {
  provider: "qwen" as RuntimeSettingsPayload["provider"],
  textModel: "qwen3.7-plus",
  imageModel: "qwen-image-plus",
  textBaseUrl: "https://dashscope.aliyuncs.com/compatible-mode/v1",
  imageBaseUrl: "https://dashscope.aliyuncs.com/api/v1",
  videoModel: "minimax-h3-local",
  videoBaseUrl: "http://127.0.0.1:8787",
};

export function LlmSettings({ open, onOpenChange, onSaved }: LlmSettingsProps) {
  const [settings, setSettings] = useState<RuntimeSettings | null>(null);
  const [kind, setKind] = useState<SettingsKind>("text");
  const [provider, setProvider] = useState<RuntimeSettingsPayload["provider"]>(defaults.provider);
  const [apiKey, setApiKey] = useState("");
  const [model, setModel] = useState(defaults.textModel);
  const [baseUrl, setBaseUrl] = useState(defaults.textBaseUrl);
  const [applyToAgent, setApplyToAgent] = useState(true);
  const [loading, setLoading] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testToolCalling, setTestToolCalling] = useState(false);
  const [message, setMessage] = useState<{ type: "success" | "error"; text: string } | null>(null);

  useEffect(() => {
    if (!open) return;
    setMessage(null);
    setLoading(true);
    void api.getRuntimeSettings()
      .then((value) => {
        setSettings(value);
        const nextProvider = kind === "video" ? "local_h3" : value.qwen_configured || value.agent_provider === "qwen" ? "qwen" : "openai_compatible";
        setProvider(nextProvider);
        setModel(kind === "video" ? value.local_video_model : kind === "text" ? (nextProvider === "qwen" ? value.qwen_text_model : value.text_model) : (nextProvider === "qwen" ? value.qwen_image_model : value.image_model));
        setBaseUrl(kind === "video" ? value.local_video_base_url : kind === "text" ? (nextProvider === "qwen" ? value.qwen_text_base_url : value.text_base_url) : (nextProvider === "qwen" ? value.qwen_image_base_url : value.image_base_url));
      })
      .catch((cause) => setMessage({ type: "error", text: cause instanceof Error ? cause.message : "读取模型配置失败" }))
      .finally(() => setLoading(false));
  }, [open]);

  const configured = useMemo(() => {
    if (!settings) return false;
    if (kind === "video") return settings.local_video_configured;
    if (kind === "text") return provider === "qwen" ? settings.qwen_configured : settings.text_configured;
    return provider === "qwen" ? settings.qwen_image_configured : settings.image_configured;
  }, [kind, provider, settings]);

  const selectKind = (nextKind: SettingsKind) => {
    setKind(nextKind);
    if (nextKind === "video") setProvider("local_h3");
    setMessage(null);
    if (!settings) return;
    const nextProvider = provider;
    setModel(nextKind === "video" ? settings.local_video_model : nextKind === "text" ? (nextProvider === "qwen" ? settings.qwen_text_model : settings.text_model) : (nextProvider === "qwen" ? settings.qwen_image_model : settings.image_model));
    setBaseUrl(nextKind === "video" ? settings.local_video_base_url : nextKind === "text" ? (nextProvider === "qwen" ? settings.qwen_text_base_url : settings.text_base_url) : (nextProvider === "qwen" ? settings.qwen_image_base_url : settings.image_base_url));
  };

  const selectProvider = (nextProvider: RuntimeSettingsPayload["provider"]) => {
    setProvider(nextProvider);
    setApiKey("");
    if (!settings) return;
    setModel(kind === "video" ? settings.local_video_model : kind === "text" ? (nextProvider === "qwen" ? settings.qwen_text_model : settings.text_model) : (nextProvider === "qwen" ? settings.qwen_image_model : settings.image_model));
    setBaseUrl(kind === "video" ? settings.local_video_base_url : kind === "text" ? (nextProvider === "qwen" ? settings.qwen_text_base_url : settings.text_base_url) : (nextProvider === "qwen" ? settings.qwen_image_base_url : settings.image_base_url));
  };

  const payload = (): RuntimeSettingsPayload => ({
    provider,
    kind,
    api_key: kind === "video" ? "" : apiKey,
    model,
    base_url: baseUrl,
    apply_to_agent: kind === "text" && applyToAgent,
  });

  const save = async (shouldTest = false) => {
    setMessage(null);
    if (!model.trim()) {
      setMessage({ type: "error", text: "请先填写模型名称" });
      return;
    }
    if (kind !== "video" && !apiKey.trim() && !configured) {
      setMessage({ type: "error", text: "首次配置需要填写 API Key" });
      return;
    }
    if (shouldTest) setTesting(true); else setLoading(true);
    try {
      if (shouldTest) {
        const result = await api.testRuntimeSettings({ ...payload(), test_tool_calling: testToolCalling });
        setMessage({ type: result.ok ? "success" : "error", text: result.message });
        return;
      }
      const next = await api.updateRuntimeSettings(payload());
      setSettings(next);
      setApiKey("");
      setMessage({ type: "success", text: "配置已保存，当前 API 进程立即生效。" });
      onSaved?.();
    } catch (cause) {
      setMessage({ type: "error", text: cause instanceof Error ? cause.message : "配置保存失败" });
    } finally {
      setLoading(false);
      setTesting(false);
    }
  };

  const dialogRef = useDialogA11y({
    open,
    onClose: () => onOpenChange(false),
    disabled: loading || testing,
  });

  if (!open) return null;

  return (
    <div
      ref={dialogRef}
      tabIndex={-1}
      className="fixed inset-0 z-[var(--z-modal)] flex items-center justify-center bg-[var(--color-scrim)] p-4 backdrop-blur-sm"
      role="dialog"
      aria-modal="true"
      aria-label="模型设置"
      onClick={(event) => {
        if (event.target === event.currentTarget && !loading && !testing) {
          onOpenChange(false);
        }
      }}
    >
      <Card
        className="w-full max-w-xl border-[var(--color-rule)] bg-[var(--color-sheet)] text-[var(--color-ink)] shadow-[var(--shadow-modal)]"
        onClick={(event) => event.stopPropagation()}
      >
        <CardHeader className="border-b border-[var(--color-rule)] pb-4">
          <div className="flex items-start justify-between gap-4">
            <div>
              <CardTitle className="flex items-center gap-2 text-xl text-[var(--color-ink)]"><Settings2 className="size-5 text-[var(--color-accent)]" />模型设置</CardTitle>
              <CardDescription className="mt-2 text-[var(--color-muted)]">本地开发快速配置。Key 只写入本机 .env，不会回显到页面或项目数据。</CardDescription>
            </div>
            <Button variant="ghost" size="icon" aria-label="关闭设置" onClick={() => onOpenChange(false)}><X /></Button>
          </div>
          <div className="mt-4 flex gap-2 rounded-xl bg-[var(--color-paper-2)] p-1">
            {(["text", "image", "video"] as const).map((item) => (
              <Button key={item} type="button" variant={kind === item ? "secondary" : "ghost"} className="flex-1" onClick={() => selectKind(item)}>
                {item === "text" ? "文本模型" : item === "image" ? "图片模型" : "视频模型"}
              </Button>
            ))}
          </div>
        </CardHeader>
        <CardContent className="space-y-5 pt-5">
          {!settings?.runtime_enabled && !loading ? (
            <div className="flex gap-3 rounded-xl border border-[var(--color-warn)] bg-[var(--color-warn-soft)] p-3 text-sm text-[var(--color-ink)]"><TriangleAlert className="mt-0.5 size-4 shrink-0 text-[var(--color-warn)]" /><span>运行时设置只在 development 环境开放，请改用部署环境的 Secret 管理。</span></div>
          ) : null}
          <div className="flex items-center justify-between">
            <div><p className="font-medium text-[var(--color-ink)]">{kind === "text" ? "文本 / Agent" : kind === "image" ? "图片生成" : "视频生成"}</p><p className="text-xs text-[var(--color-muted)]">{configured ? kind === "video" ? "本地服务已配置" : "当前已配置，可留空 Key 仅更新模型" : "尚未配置"}</p></div>
            <Badge variant={configured ? "secondary" : "outline"} className={configured ? "text-[var(--color-success)]" : "text-[var(--color-muted)]"}>{configured ? <><CheckCircle2 />已配置</> : "待配置"}</Badge>
          </div>
          <div className="grid gap-4 sm:grid-cols-2">
            <div className="space-y-2"><Label htmlFor="settings-provider">服务商</Label><select id="settings-provider" disabled={kind === "video"} className="h-8 w-full rounded-2xl border border-[var(--color-rule)] bg-[var(--color-paper)] px-3 text-sm text-[var(--color-ink)] outline-none focus-visible:outline-2 focus-visible:outline-[var(--color-focus)]" value={provider} onChange={(event) => selectProvider(event.target.value as RuntimeSettingsPayload["provider"])}><option value="qwen">阿里云百炼 · 千问</option><option value="openai_compatible">OpenAI Compatible</option>{kind === "video" ? <option value="local_h3">本地 H3</option> : null}</select></div>
            <div className="space-y-2"><Label htmlFor="settings-model">模型名称</Label><Input id="settings-model" value={model} onChange={(event) => setModel(event.target.value)} placeholder={kind === "text" ? defaults.textModel : defaults.imageModel} /></div>
          </div>
          {kind !== "video" ? <div className="space-y-2"><Label htmlFor="settings-key"><KeyRound className="size-4 text-[var(--color-muted)]" />API Key</Label><Input id="settings-key" type="password" autoComplete="new-password" value={apiKey} onChange={(event) => setApiKey(event.target.value)} placeholder={configured ? "已配置（留空保持不变）" : "粘贴服务商 API Key"} /></div> : null}
          <div className="space-y-2"><Label htmlFor="settings-base-url">Base URL</Label><Input id="settings-base-url" value={baseUrl} onChange={(event) => setBaseUrl(event.target.value)} placeholder={kind === "text" ? defaults.textBaseUrl : defaults.imageBaseUrl} /></div>
          {kind === "text" ? <label className="flex cursor-pointer items-center gap-2 text-sm text-[var(--color-ink-2)]"><input type="checkbox" checked={applyToAgent} onChange={(event) => setApplyToAgent(event.target.checked)} className="size-4 accent-[var(--color-accent)]" />同步给 Chat Agent 使用</label> : <p className="text-xs text-[var(--color-muted)]">{kind === "video" ? "填写本地视频服务地址和模型名，保存后视频节点会立即使用。" : "图片模型不会在这里发起真实请求，保存后可在图片节点中验证。"}</p>}
          {message ? <div className={`rounded-xl border p-3 text-sm ${message.type === "success" ? "border-[var(--color-success)] bg-[var(--color-success-soft)] text-[var(--color-success)]" : "border-[var(--color-error)] bg-[var(--color-error-soft)] text-[var(--color-error)]"}`}>{message.text}</div> : null}
          {kind === "text" ? <label className="flex cursor-pointer items-center gap-2 text-xs text-[var(--color-muted)]"><input type="checkbox" checked={testToolCalling} disabled={loading || testing} onChange={(event) => setTestToolCalling(event.target.checked)} className="size-4 accent-[var(--color-accent)]" />测试工具调用（1 次文本请求，会消耗少量 Token）</label> : null}
          <div className="flex flex-col-reverse gap-2 border-t border-[var(--color-rule)] pt-4 sm:flex-row sm:justify-end">
            <Button type="button" variant="ghost" onClick={() => onOpenChange(false)}>取消</Button>
            {kind === "text" ? <Button type="button" variant="outline" disabled={loading || testing} onClick={() => void save(true)}>{testing ? <LoaderCircle className="animate-spin" /> : null}测试连接</Button> : null}
            <Button type="button" disabled={loading || testing || !settings?.runtime_enabled} onClick={() => void save(false)}>{loading ? <LoaderCircle className="animate-spin" /> : null}保存配置</Button>
          </div>
        </CardContent>
      </Card>
    </div>
  );
}
