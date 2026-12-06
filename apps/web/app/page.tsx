"use client";

import Link from "next/link";
import { ArrowUpRight, Sparkles } from "lucide-react";
import { useCallback, useMemo, useRef, useState } from "react";
import { HomeComposer } from "@/components/home-composer";
import { inspirationCases, type InspirationCase } from "@/data/inspiration-cases";

type RatioFilter = "all" | "portrait" | "square" | "landscape" | "other";

const RATIO_FILTERS: { id: RatioFilter; label: string }[] = [
  { id: "all", label: "全部案例" },
  { id: "portrait", label: "竖屏 9:16" },
  { id: "square", label: "方形 1:1" },
  { id: "landscape", label: "横屏 16:9" },
  { id: "other", label: "其他画幅" },
];

function matchRatioFilter(size: string, filter: RatioFilter): boolean {
  if (filter === "all") return true;
  if (filter === "portrait") return size === "9:16" || size === "3:4" || size === "2:3";
  if (filter === "square") return size === "1:1";
  if (filter === "landscape") return size === "16:9" || size === "4:3" || size === "21:9";
  return !size;
}

export default function Home() {
  const [prefillPrompt, setPrefillPrompt] = useState("");
  const [activeCaseId, setActiveCaseId] = useState<number | null>(null);
  const [ratioFilter, setRatioFilter] = useState<RatioFilter>("all");
  const composerRef = useRef<HTMLDivElement>(null);

  const fillAgentFromCase = useCallback((caseItem: InspirationCase) => {
    setPrefillPrompt(caseItem.prompt);
    setActiveCaseId(caseItem.id);
    // 让 Agent Chat 输入框滚到视口，用户看到 prompt 已填入
    requestAnimationFrame(() => {
      composerRef.current?.scrollIntoView({ behavior: "smooth", block: "center" });
      composerRef.current?.querySelector("textarea")?.focus();
    });
  }, []);

  const visibleCases = useMemo(
    () => inspirationCases.filter((item) => matchRatioFilter(item.size, ratioFilter)),
    [ratioFilter],
  );

  const activeCase = useMemo(
    () => (activeCaseId ? inspirationCases.find((c) => c.id === activeCaseId) ?? null : null),
    [activeCaseId],
  );

  return (
    <main className="showcase-home">
      <div className="bloom-stage-backdrop" aria-hidden="true">
        <div className="bloom-stage-grid" />
      </div>

      <header className="showcase-nav">
        <div className="container showcase-nav__inner">
          <Link href="/" className="showcase-logo" aria-label="灵感工场首页">
            <span className="showcase-logo__bezel" aria-hidden="true">
              <span className="showcase-logo__cap" />
            </span>
            <span>灵感工场</span>
          </Link>
          <nav className="showcase-nav-links" aria-label="主导航">
            <a href="#cases">案例库</a>
            <Link href="/dashboard" className="showcase-nav__action">
              <span>进入工作台</span>
              <ArrowUpRight size={16} aria-hidden="true" />
            </Link>
          </nav>
        </div>
      </header>

      <section className="showcase-hero">
        <div className="container showcase-hero__grid">
          <div className="showcase-hero__copy">
            <h1>一句话，启动分镜工作流</h1>
            <p className="lead showcase-intro">
              告诉 Agent 你的想法，自动创建项目与首镜；或从下方案例中挑选一条，把提示词填入右侧工作台。
            </p>
            <div className="showcase-hero__actions">
              <a href="#cases" className="showcase-hero__secondary">
                <span>浏览 {inspirationCases.length} 个案例</span>
                <Sparkles size={15} aria-hidden="true" />
              </a>
              <Link href="/dashboard" className="showcase-hero__link">
                打开我的项目
              </Link>
            </div>
          </div>

          <div ref={composerRef} className="showcase-hero__stage">
            <HomeComposer
              prefillPrompt={prefillPrompt}
              activeCase={activeCase}
              onClearCase={() => {
                setPrefillPrompt("");
                setActiveCaseId(null);
              }}
            />
          </div>
        </div>
      </section>

      <section id="cases" className="showcase-cases" aria-labelledby="cases-heading">
        <div className="container">
          <div className="showcase-section-head">
            <div className="showcase-section-head__copy">
              <div className="showcase-section-head__title">
                <h2 id="cases-heading">分镜与视觉案例</h2>
                <span className="bloom-case-count" aria-hidden="true">{visibleCases.length}</span>
              </div>
              <p className="lead">
                点击任意案例卡片，提示词自动填入上方 Agent Chat 并带出对应画幅。
              </p>
            </div>
            <div className="showcase-filter-row" role="tablist" aria-label="按画幅筛选案例">
              {RATIO_FILTERS.map((tab, index) => (
                <button
                  key={tab.id}
                  type="button"
                  role="tab"
                  tabIndex={ratioFilter === tab.id ? 0 : -1}
                  aria-selected={ratioFilter === tab.id}
                  className={`showcase-filter-pill ${ratioFilter === tab.id ? "is-active" : ""}`}
                  onClick={() => setRatioFilter(tab.id)}
                  onKeyDown={(event) => {
                    let nextIndex = -1;
                    if (event.key === "ArrowRight") nextIndex = (index + 1) % RATIO_FILTERS.length;
                    else if (event.key === "ArrowLeft") nextIndex = (index - 1 + RATIO_FILTERS.length) % RATIO_FILTERS.length;
                    else if (event.key === "Home") nextIndex = 0;
                    else if (event.key === "End") nextIndex = RATIO_FILTERS.length - 1;
                    if (nextIndex < 0) return;
                    event.preventDefault();
                    const nextTab = RATIO_FILTERS[nextIndex];
                    setRatioFilter(nextTab.id);
                    const tabs = event.currentTarget.parentElement?.querySelectorAll<HTMLElement>("[role='tab']");
                    tabs?.[nextIndex]?.focus();
                  }}
                >
                  {tab.label}
                </button>
              ))}
            </div>
          </div>

          <div className="showcase-grid">
            {visibleCases.map((caseItem) => {
              const isFilled = activeCaseId === caseItem.id;
              return (
                <article
                  key={caseItem.id}
                  className={`showcase-card ${isFilled ? "is-filled" : ""}`}
                  onClick={() => fillAgentFromCase(caseItem)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" || event.key === " ") {
                      event.preventDefault();
                      fillAgentFromCase(caseItem);
                    }
                  }}
                  role="button"
                  tabIndex={0}
                  aria-label={`将「${caseItem.keywords}」的提示词填入 Agent Chat`}
                >
                  <div className="showcase-card__frame">
                    <img src={caseItem.picture} alt={caseItem.keywords} loading="lazy" />
                    {isFilled ? (
                      <div className="showcase-card-filled" aria-hidden="true">已填入</div>
                    ) : null}
                  </div>
                  <div className="showcase-card-meta">
                    <div className="showcase-card-meta-tags">
                      <h3>{caseItem.keywords}</h3>
                      <div className="showcase-card-specs">
                        {caseItem.size ? <span className="showcase-card-meta-sub">{caseItem.size}</span> : null}
                        {caseItem.qualityLevel ? (
                          <span className="showcase-card-meta-sub">{caseItem.qualityLevel}</span>
                        ) : null}
                      </div>
                    </div>
                    <span className="showcase-card__cta">
                      <span>{isFilled ? "已填入上方" : "填入 Agent"}</span>
                      <ArrowUpRight size={15} aria-hidden="true" />
                    </span>
                  </div>
                </article>
              );
            })}
          </div>
        </div>
      </section>

      <footer className="showcase-footer">
        <div className="container showcase-footer__inner">
          <p className="showcase-footer__statement">从第一句话到可编排的镜头工作流。</p>
          <div className="showcase-footer__links">
            <a href="#cases">灵感案例</a>
            <Link href="/dashboard">进入工作台</Link>
          </div>
        </div>
      </footer>
    </main>
  );
}
