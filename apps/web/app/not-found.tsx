import Link from "next/link";

export default function NotFound() {
  return (
    <main className="app-not-found">
      <div className="app-not-found__panel">
        <h1>404 页面不存在</h1>
        <p>项目可能已被删除，或者当前链接已经失效。</p>
        <Link href="/dashboard" className="app-not-found__link">返回项目列表</Link>
      </div>
    </main>
  );
}
