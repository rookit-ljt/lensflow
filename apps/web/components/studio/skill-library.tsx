"use client";

import { useEffect, useMemo, useState } from "react";
import {
  Check,
  ExternalLink,
  Plus,
  Search,
  Star,
  Trash2,
  Wrench,
  X,
} from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import type { AgentSkill } from "@/lib/api";
import { generateUUID } from "@/lib/utils";

export type ChatSkill = AgentSkill & {
  instruction: string;
  origin: "builtin" | "custom";
};

type SkillLibraryProps = {
  open: boolean;
  skills: AgentSkill[];
  selectedSkillId?: string | null;
  onClose: () => void;
  onSelect: (skill: ChatSkill | null) => void;
};

type SkillTab = "通用" | "收藏" | "我的";

const customStorageKey = "ai-video-studio.chat-skills.v1";
const favoriteStorageKey = "ai-video-studio.chat-skill-favorites.v1";

function readStorage<T>(key: string, fallback: T): T {
  try {
    const value = window.localStorage.getItem(key);
    return value ? JSON.parse(value) as T : fallback;
  } catch {
    return fallback;
  }
}

function toChatSkill(skill: AgentSkill): ChatSkill {
  return { ...skill, instruction: skill.instruction ?? "", origin: "builtin" };
}

export function SkillLibrary({ open, skills, selectedSkillId, onClose, onSelect }: SkillLibraryProps) {
  const [tab, setTab] = useState<SkillTab>("通用");
  const [query, setQuery] = useState("");
  const [showCreate, setShowCreate] = useState(false);
  const [customSkills, setCustomSkills] = useState<ChatSkill[]>([]);
  const [favorites, setFavorites] = useState<string[]>([]);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [instruction, setInstruction] = useState("");
  const [createError, setCreateError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setCustomSkills(readStorage<ChatSkill[]>(customStorageKey, []));
    setFavorites(readStorage<string[]>(favoriteStorageKey, []));
    setCreateError(null);
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      if (showCreate) {
        setShowCreate(false);
        setCreateError(null);
        return;
      }
      onClose();
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [onClose, open, showCreate]);

  const allSkills = useMemo(() => [...skills.map(toChatSkill), ...customSkills], [customSkills, skills]);
  const visibleSkills = useMemo(() => {
    const normalized = query.trim().toLocaleLowerCase();
    return allSkills.filter((skill) => {
      if (tab === "通用" && skill.origin !== "builtin") return false;
      if (tab === "收藏" && !favorites.includes(skill.id)) return false;
      if (tab === "我的" && skill.origin !== "custom") return false;
      if (normalized && ![skill.name, skill.slug, skill.description, ...skill.tags].join(" ").toLocaleLowerCase().includes(normalized)) return false;
      return true;
    });
  }, [allSkills, favorites, query, tab]);

  const toggleFavorite = (skill: ChatSkill) => {
    const next = favorites.includes(skill.id)
      ? favorites.filter((id) => id !== skill.id)
      : [...favorites, skill.id];
    setFavorites(next);
    window.localStorage.setItem(favoriteStorageKey, JSON.stringify(next));
  };

  const createSkill = () => {
    const trimmedName = name.trim();
    const trimmedInstruction = instruction.trim();
    if (!trimmedName) {
      setCreateError("请填写 Skill 名称");
      return;
    }
    if (!trimmedInstruction) {
      setCreateError("请填写执行规则 / 提示词说明");
      return;
    }
    setCreateError(null);
    const id = `custom-${generateUUID()}`;
    const next: ChatSkill = {
      id,
      name: trimmedName,
      slug: `/${trimmedName.toLocaleLowerCase().replace(/[^a-z0-9\u4e00-\u9fa5]+/g, "-").replace(/^-|-$/g, "") || "custom"}`,
      description: description.trim() || "我的自定义创作 Skill",
      category: "我的",
      tags: ["自定义"],
      source: "我的 Skill",
      source_url: "",
      stars: null,
      license: "个人规则",
      featured: false,
      instruction: trimmedInstruction,
      origin: "custom",
    };
    const nextSkills = [next, ...customSkills];
    setCustomSkills(nextSkills);
    window.localStorage.setItem(customStorageKey, JSON.stringify(nextSkills));
    setTab("我的");
    setShowCreate(false);
    setName("");
    setDescription("");
    setInstruction("");
    onSelect(next);
  };

  const deleteCustomSkill = (skill: ChatSkill) => {
    const nextSkills = customSkills.filter((item) => item.id !== skill.id);
    setCustomSkills(nextSkills);
    window.localStorage.setItem(customStorageKey, JSON.stringify(nextSkills));
    if (selectedSkillId === skill.id) {
      onSelect(null);
    }
  };

  if (!open) return null;

  return (
    <section className="skill-library" aria-label="Skill 库">
      <header className="skill-library__header">
        <div><h2>Agent Skill</h2></div>
        <div className="skill-library__header-actions">
          <Button
            type="button"
            variant={showCreate ? "secondary" : "outline"}
            size="sm"
            onClick={() => {
              setCreateError(null);
              setShowCreate((current) => !current);
            }}
          >
            <Plus />{showCreate ? "取消新建" : "新建"}
          </Button>
          <Button type="button" variant="ghost" size="icon-sm" onClick={onClose} aria-label="关闭"><X /></Button>
        </div>
      </header>

      {showCreate ? (
        <div className="skill-library__create" aria-label="新建自定义 Skill">
          <Input
            value={name}
            onChange={(event) => {
              setName(event.target.value);
              if (createError) setCreateError(null);
            }}
            placeholder="Skill 名称（如：赛博霓虹分镜师）"
            aria-label="Skill 名称"
          />
          <Input
            value={description}
            onChange={(event) => setDescription(event.target.value)}
            placeholder="一句话简介（可选）"
            aria-label="Skill 简介"
          />
          <Textarea
            rows={3}
            value={instruction}
            onChange={(event) => {
              setInstruction(event.target.value);
              if (createError) setCreateError(null);
            }}
            placeholder="输入注入给 Agent 的系统规则 / 创作偏好（必填）"
            aria-label="Skill 执行规则"
          />
          {createError ? <p className="skill-library__create-error" role="alert">{createError}</p> : null}
          <div className="skill-library__create-actions">
            <Button type="button" size="sm" onClick={createSkill}>保存并启用</Button>
          </div>
        </div>
      ) : null}

      <div className="skill-library__toolbar">
        <nav className="skill-library__tabs" role="tablist" aria-label="Skill 分类">
          {(["通用", "收藏", "我的"] as const).map((item) => (
            <button
              key={item}
              type="button"
              role="tab"
              aria-selected={tab === item}
              className={tab === item ? "is-active" : undefined}
              onClick={() => setTab(item)}
            >
              {item}
            </button>
          ))}
        </nav>
        <label className="skill-library__search"><Search /><Input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="搜索 Skill" /></label>
      </div>

      <div className="skill-library__list">
        {visibleSkills.length ? visibleSkills.map((skill) => {
          const selected = selectedSkillId === skill.id;
          const favorite = favorites.includes(skill.id);
          return (
            <article className={`skill-library__item ${selected ? "is-selected" : ""}`} key={skill.id}>
              <button type="button" className="skill-library__item-main" onClick={() => onSelect(selected ? null : skill)}>
                <span className="skill-library__icon"><Wrench /></span>
                <span className="skill-library__copy"><strong>{skill.name}</strong><code>{skill.slug}</code><small>{skill.description}</small><span className="skill-library__tags">{skill.tags.map((tag) => <em key={tag}>{tag}</em>)}</span></span>
              </button>
              <div className="skill-library__item-actions">
                {selected ? <Badge className="skill-library__selected-badge"><Check />已启用</Badge> : null}
                {skill.stars ? <Badge variant="outline">★ {skill.stars}</Badge> : null}
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-xs"
                  aria-label={favorite ? `取消收藏 ${skill.name}` : `收藏 ${skill.name}`}
                  aria-pressed={favorite}
                  onClick={() => toggleFavorite(skill)}
                >
                  <Star className={favorite ? "fill-current text-[var(--color-accent)]" : undefined} />
                </Button>
                {skill.origin === "custom" ? (
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    aria-label={`删除自定义 Skill ${skill.name}`}
                    onClick={() => deleteCustomSkill(skill)}
                  >
                    <Trash2 />
                  </Button>
                ) : null}
                {skill.source_url ? <a href={skill.source_url} target="_blank" rel="noreferrer" aria-label="查看来源"><ExternalLink /></a> : null}
              </div>
            </article>
          );
        }) : <div className="skill-library__empty"><Wrench /><strong>还没有匹配的 Skill</strong><span>尝试搜索“分镜”“首尾帧”或点击右上角“新建”创建自己的 Skill。</span></div>}
      </div>
    </section>
  );
}
