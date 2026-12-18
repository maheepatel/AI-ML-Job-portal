import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { outreachApi, ownerApi, ownerToken, type OutreachItem, type OwnerApp, type MailStatus, type QueueResponse, type ScrapeStatus, type Tailored } from "../api";
import { timeAgo } from "../format";
import { ScoreRing, TrustBadge } from "../components/ui";

type Tab = "direct" | "tailor" | "batch" | "backlog" | "tracker" | "outreach";

export default function Apply() {
  const [authed, setAuthed] = useState<boolean | null>(null);
  const [features, setFeatures] = useState<Record<string, boolean>>({});

  useEffect(() => {
    document.title = "Apply queue · Gradient";
    if (!ownerToken.get()) return setAuthed(false);
    ownerApi.me().then((r) => { setFeatures(r.features); setAuthed(true); }).catch(() => setAuthed(false));
  }, []);

  if (authed === null) return <div className="container owner"><p className="muted">Checking…</p></div>;
  if (!authed) return <Login onOk={(f) => { setFeatures(f); setAuthed(true); }} />;
  return <Owner features={features} onLogout={() => { ownerToken.clear(); setAuthed(false); }} />;
}

function Login({ onOk }: { onOk: (f: Record<string, boolean>) => void }) {
  const [pw, setPw] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setErr(null);
    try {
      const r = await ownerApi.me(pw);
      ownerToken.set(pw);
      onOk(r.features);
    } catch (x) {
      const status = (x as { status?: number }).status;
      setErr(status === 404 ? "Owner tools are off: set GRADIENT_ADMIN_TOKEN on Render first." : (x as Error).message);
    }
  };
  return (
    <div className="container owner" style={{ maxWidth: 440 }}>
      <h1 className="owner-h1">Owner sign-in</h1>
      <p className="muted">Your apply queue, tailored CVs and the scrape-now button live here.</p>
      <form onSubmit={submit} className="owner-login">
        <label htmlFor="pw" className="caption">Owner password (GRADIENT_ADMIN_TOKEN)</label>
        <input id="pw" type="password" value={pw} onChange={(e) => setPw(e.target.value)} autoComplete="current-password" required />
        <button className="btn btn-ink btn-sm" type="submit">Sign in</button>
        {err && <p className="owner-err" role="alert">{err}</p>}
      </form>
    </div>
  );
}

function Owner({ features, onLogout }: { features: Record<string, boolean>; onLogout: () => void }) {
  const [tab, setTab] = useState<Tab>("direct");
  const [data, setData] = useState<QueueResponse | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [building, setBuilding] = useState(false);

  const load = useCallback(() => {
    setErr(null);
    if (tab === "outreach" || tab === "batch") return;
    const view = tab === "tracker" ? "tracker" : tab === "backlog" ? "backlog" : "today";
    ownerApi.queue(view).then(setData).catch((e) => setErr(e.message));
  }, [tab]);
  useEffect(load, [load]);

  const build = async () => {
    setBuilding(true);
    try { await ownerApi.build(); load(); } catch (e) { setErr((e as Error).message); } finally { setBuilding(false); }
  };

  const patch = async (a: OwnerApp, body: { status?: string; notes?: string; follow_up_days?: number }) => {
    try {
      const next = await ownerApi.update(a.id, body);
      setData((d) => d && { ...d, items: d.items.map((x) => (x.id === a.id ? next : x)).filter((x) => tab === "tracker" || x.status === "queued") });
    } catch (e) { setErr((e as Error).message); }
  };

  const items = (data?.items ?? []).filter((a) => (tab === "direct" ? a.lane === "direct" : tab === "tailor" ? a.lane === "tailor" : true));
  const lanes = { direct: data?.items.filter((a) => a.lane === "direct").length, tailor: data?.items.filter((a) => a.lane === "tailor").length };

  return (
    <div className="container owner">
      <div className="owner-head">
        <div>
          <div className="eyebrow">Owner</div>
          <h1 className="owner-h1">Apply queue</h1>
          {data && (
            <p className="muted" style={{ margin: 0 }}>
              {data.queued_today}/{data.cap} queued today · {data.applied_total} applied overall
              {data.callback_rate != null && ` · ${data.callback_rate}% callback rate`}
            </p>
          )}
        </div>
        <div className="owner-actions">
          <button type="button" className="btn btn-ghost" onClick={build} disabled={building}>{building ? "Finding roles…" : "Top up today's queue"}</button>
          <button type="button" className="btn btn-ghost" onClick={onLogout}>Sign out</button>
        </div>
      </div>

      <ScrapePanel enabled={!!features.scrape_button} onDone={load} />

      {!features.tailoring && <p className="owner-note">CV tailoring is off: add GRADIENT_GROQ_API_KEY and GRADIENT_MASTER_CV_JSON on Render.</p>}

      <div className="chips" role="tablist" style={{ marginBottom: 16 }}>
        {([["direct", `Ready to apply${tab !== "tracker" && tab !== "backlog" && lanes.direct != null ? ` (${lanes.direct})` : ""}`],
           ["tailor", `Tailor CV first${tab !== "tracker" && tab !== "backlog" && lanes.tailor != null ? ` (${lanes.tailor})` : ""}`],
           ["batch", "Review & approve"], ["backlog", "Earlier days"], ["tracker", "Tracker"], ["outreach", "Cold emails"]] as [Tab, string][]).map(([t, label]) => (
          <button key={t} type="button" role="tab" aria-selected={tab === t} className={`chip${tab === t ? " on" : ""}`} onClick={() => setTab(t)}>{label}</button>
        ))}
      </div>

      {err && <p className="owner-err" role="alert">{err}</p>}
      {tab === "outreach" && <OutreachLog />}
      {tab === "batch" && <BatchReview />}
      {tab !== "outreach" && tab !== "batch" && !data && !err && <p className="muted">Loading…</p>}
      {tab !== "outreach" && tab !== "batch" && tab !== "tracker" && data && items.length === 0 && (
        <div className="empty">
          Nothing here. Click “Top up today's queue”, or wait for the next sweep.
        </div>
      )}
      <div className="owner-list">
        {tab === "tracker" && data && <TrackerView items={items} counts={data.counts} onPatch={patch} onReload={load} />}
        {tab !== "outreach" && tab !== "batch" && tab !== "tracker" && items.map((a) =>
          <QueueCard key={a.id} a={a} canTailor={!!features.tailoring} onPatch={(b) => patch(a, b)} />)}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------- prepare + approve in batches

function BatchReview() {
  const [ready, setReady] = useState<OwnerApp[] | null>(null);
  const [approved, setApproved] = useState<OwnerApp[]>([]);
  const [picked, setPicked] = useState<Set<number>>(new Set());
  const [busy, setBusy] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const [open, setOpen] = useState<number | null>(null);

  const load = useCallback(() => {
    ownerApi.batch("ready").then((r) => setReady(r.items)).catch((e) => setMsg(e.message));
    ownerApi.batch("approved").then((r) => setApproved(r.items)).catch(() => {});
  }, []);
  useEffect(load, [load]);

  const prepare = async () => {
    setBusy("prepare"); setMsg(null);
    try {
      const r = await ownerApi.prepare({ limit: 10 });
      setMsg(`${r.prepared.length} applications prepared.${r.warnings.length ? " " + r.warnings.join(" ") : ""}`);
      load();
    } catch (e) { setMsg((e as Error).message); } finally { setBusy(null); }
  };
  const approve = async () => {
    setBusy("approve"); setMsg(null);
    try {
      const r = await ownerApi.approve([...picked]);
      setMsg(`${r.approved.length} approved. Run scripts/apply_assist.py on your computer to fill them; you press Submit on each.`);
      setPicked(new Set()); load();
    } catch (e) { setMsg((e as Error).message); } finally { setBusy(null); }
  };
  const toggle = (id: number) => setPicked((p) => { const n = new Set(p); if (n.has(id)) n.delete(id); else n.add(id); return n; });

  return (
    <div>
      <p className="muted" style={{ marginTop: 0 }}>
        Prepare turns the top queued roles into full applications: form link, CV, cover letter and answers.
        Nothing is sent until you tick roles and approve them, and even then you press Submit yourself.
      </p>
      <div className="owner-actions" style={{ marginBottom: 12 }}>
        <button type="button" className="btn btn-ghost" onClick={prepare} disabled={!!busy}>{busy === "prepare" ? "Preparing…" : "Prepare next 10"}</button>
        <button type="button" className="btn btn-ink btn-sm" onClick={approve} disabled={!!busy || picked.size === 0}>
          {busy === "approve" ? "Approving…" : `Approve ${picked.size || ""} selected`}
        </button>
        {ready && ready.length > 0 && (
          <button type="button" className="btn btn-ghost" onClick={() => setPicked(new Set(ready.map((a) => a.id)))}>Select all</button>
        )}
      </div>
      {msg && <p className="owner-note" role="status">{msg}</p>}
      {ready === null ? <p className="muted">Loading…</p> : ready.length === 0 ? (
        <div className="empty">No prepared applications. Click “Prepare next 10”.</div>
      ) : (
        <div className="owner-list">
          {ready.map((a) => a.job && a.packet && (
            <article key={a.id} className="owner-card">
              <div className="owner-card-top">
                <label style={{ display: "flex", gap: 10, alignItems: "flex-start", cursor: "pointer" }}>
                  <input type="checkbox" checked={picked.has(a.id)} onChange={() => toggle(a.id)} aria-label={`Approve ${a.job.title} at ${a.job.company}`} />
                  <span>
                    <b>{a.job.title}</b> · {a.job.company}
                    <span className="muted"> · {a.score}% match · {a.packet.target.ats} · {a.packet.cv === "tailored" ? "tailored CV" : "master CV"}</span>
                  </span>
                </label>
                <a className="btn btn-ghost" style={{ marginLeft: "auto" }} href={a.packet.target.form_url} target="_blank" rel="noreferrer noopener">Open form</a>
              </div>
              {a.packet.needs_you.length > 0 && <p className="owner-due" style={{ margin: "6px 0" }}>Needs you: {a.packet.needs_you.join("; ")}</p>}
              {!a.packet.target.autofill && <p className="muted" style={{ margin: "6px 0" }}>This form can't be auto-filled; use the answers below.</p>}
              <button type="button" className="btn btn-ghost" onClick={() => setOpen(open === a.id ? null : a.id)}>{open === a.id ? "Hide details" : "Cover letter & answers"}</button>
              {open === a.id && (
                <div style={{ marginTop: 8 }}>
                  <pre style={{ whiteSpace: "pre-wrap", fontFamily: "inherit" }}>{a.packet.cover_letter}</pre>
                  <ul>{a.packet.fields.filter((f) => f.value).map((f) => <li key={f.label}><b>{f.label}:</b> {f.value.slice(0, 200)}</li>)}</ul>
                </div>
              )}
            </article>
          ))}
        </div>
      )}
      {approved.length > 0 && (
        <p className="muted" style={{ marginTop: 16 }}>
          {approved.length} approved and waiting to be filled: {approved.map((a) => a.job?.company).join(", ")}.
        </p>
      )}
    </div>
  );
}

// ---------------------------------------------------------------- scrape now

function ScrapePanel({ enabled, onDone }: { enabled: boolean; onDone: () => void }) {
  const [st, setSt] = useState<ScrapeStatus | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const wasRunning = useRef(false);

  const poll = useCallback(() => ownerApi.scrapeStatus().then(setSt).catch(() => {}), []);
  useEffect(() => { if (enabled) poll(); }, [enabled, poll]);

  const running = !!st?.run && st.run.status !== "completed";
  useEffect(() => {
    if (!running) {
      if (wasRunning.current && st?.run) {
        const ok = st.run.conclusion === "success";
        setMsg(ok ? "Sweep finished. The email with today's queue is on its way." : `Sweep ended: ${st.run.conclusion}.`);
        try {
          if ("Notification" in window && Notification.permission === "granted") new Notification("Gradient sweep finished", { body: ok ? "New roles are in your queue." : `Result: ${st.run.conclusion}` });
        } catch { /* notifications unsupported */ }
        onDone();
      }
      wasRunning.current = false;
      return;
    }
    wasRunning.current = true;
    const t = setInterval(poll, 15000);
    return () => clearInterval(t);
  }, [running, st, poll, onDone]);

  // Count down locally between polls so the ETA moves every second.
  const [now, setNow] = useState(Date.now());
  useEffect(() => { if (!running) return; const t = setInterval(() => setNow(Date.now()), 1000); return () => clearInterval(t); }, [running]);

  const start = async () => {
    setMsg(null);
    try { if ("Notification" in window && Notification.permission === "default") await Notification.requestPermission(); } catch { /* ignore */ }
    try {
      const r = await ownerApi.scrape();
      setMsg(r.started ? "Started. GitHub takes ~20 s to pick it up." : r.reason ?? "Not started");
      setTimeout(poll, 8000);
    } catch (e) { setMsg((e as Error).message); }
  };

  if (!enabled) {
    return <p className="owner-note">Scrape-now button is off: add GRADIENT_GITHUB_TOKEN on Render. Sweeps still run twice a day.</p>;
  }
  const startedAt = st?.run ? new Date(st.run.started_at ?? st.run.created_at).getTime() : 0;
  const elapsed = running ? Math.max(0, (now - startedAt) / 1000) : 0;
  const total = st?.expected_seconds ?? 900;
  const left = Math.max(0, total - elapsed);
  const pct = running ? Math.min(97, (elapsed / total) * 100) : 0;

  return (
    <section className="owner-scrape" aria-live="polite">
      <div>
        <b>{running ? (st?.run?.status === "queued" ? "Sweep queued on GitHub…" : "Sweep running") : "Scrape every source now"}</b>
        <div className="caption">
          {running ? `About ${fmt(left)} left (a sweep usually takes ${fmt(total)})`
            : st?.last_sweep ? `Last sweep ${timeAgo(st.last_sweep.finished_at)} · ${st.last_sweep.kept?.toLocaleString() ?? 0} roles` : "Runs on GitHub Actions, ~15–20 min"}
          {st?.run && <> · <a href={st.run.url} target="_blank" rel="noreferrer">GitHub run</a></>}
        </div>
        {running && <div className="owner-bar"><span style={{ width: `${pct}%` }} /></div>}
        {msg && <div className="caption" style={{ marginTop: 6 }}>{msg}</div>}
        {st?.error && <div className="owner-err">{st.error}</div>}
      </div>
      <button type="button" className="btn btn-ink btn-sm" onClick={start} disabled={running}>{running ? "Running…" : "Scrape now"}</button>
    </section>
  );
}

function fmt(s: number) {
  const m = Math.round(s / 60);
  return m < 1 ? "under a minute" : `${m} min`;
}

// ---------------------------------------------------------------- queue card

function QueueCard({ a, canTailor, onPatch }: { a: OwnerApp; canTailor: boolean; onPatch: (b: { status: string }) => void }) {
  const [open, setOpen] = useState(false);
  const j = a.job;
  if (!j) return null;
  const where = j.city ?? (j.work_mode === "remote" ? "Remote" : j.country ?? "");
  const filename = `CV_${j.company.replace(/[^a-z0-9]/gi, "")}.pdf`;
  return (
    <article className="owner-card">
      <div className="owner-card-top">
        <ScoreRing value={a.score} small />
        <div style={{ flex: 1, minWidth: 0 }}>
          <Link to={`/jobs/${j.id}`} className="owner-title">{j.title}</Link>
          <div className="caption">{j.company} · {where}{j.live_since && ` · live ${timeAgo(j.live_since)}`} · via {j.source}</div>
        </div>
        {j.trust_label && <TrustBadge label={j.trust_label} />}
      </div>
      <div className="owner-skills">
        {(a.reasons.matched_skills ?? []).slice(0, 6).map((s) => <span key={s} className="skill have">{s}</span>)}
        {(a.reasons.missing_skills ?? []).slice(0, 4).map((s) => <span key={s} className="skill miss" title="The job asks for this; your CV doesn't show it">{s}</span>)}
      </div>
      {a.reasons.why && <div className="caption">{a.reasons.why.join(" · ")}</div>}
      <div className="owner-btns">
        <a className="btn btn-ink btn-sm" href={j.url ?? undefined} target="_blank" rel="noreferrer">Open &amp; apply ↗</a>
        <button type="button" className="btn btn-ghost" onClick={() => onPatch({ status: "applied" })}>Mark applied</button>
        {canTailor && <button type="button" className={`btn ${a.lane === "tailor" ? "btn-mint btn-sm" : "btn-ghost"}`} onClick={() => setOpen((o) => !o)}>{open ? "Hide CV" : a.tailored ? "Tailored CV" : "Tailor CV"}</button>}
        <button type="button" className="btn btn-ghost" onClick={() => ownerApi.pdf(a.id, "master", filename)}>Master CV</button>
        <button type="button" className="btn btn-ghost" onClick={() => onPatch({ status: "skipped" })}>Skip</button>
      </div>
      {open && <TailorPanel a={a} filename={filename} />}
    </article>
  );
}

function TailorPanel({ a, filename }: { a: OwnerApp; filename: string }) {
  const [t, setT] = useState<Tailored | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const run = useCallback(async () => {
    setBusy(true);
    setErr(null);
    try { setT(await ownerApi.tailor(a.id)); } catch (e) { setErr((e as Error).message); } finally { setBusy(false); }
  }, [a.id]);

  useEffect(() => {
    if (a.tailored) ownerApi.tailored(a.id).then(setT).catch(() => run());
    else run();
  }, [a.id, a.tailored, run]);

  if (busy) return <div className="owner-tailor"><p className="muted">Tailoring your CV to this role (10–20 s)…</p></div>;
  if (err) return <div className="owner-tailor"><p className="owner-err">{err}</p><button type="button" className="btn btn-ghost" onClick={run}>Try again</button></div>;
  if (!t) return null;

  const changed: { where: string; before: string; after: string }[] = [];
  for (const sec of ["experience", "projects"] as const) {
    for (const item of t.cv[sec]) {
      const orig = t.master[sec].find((x) => x.id === item.id);
      item.bullets.forEach((b) => { if (orig && !orig.bullets.includes(b)) changed.push({ where: item.title, before: closest(b, orig.bullets), after: b }); });
    }
  }
  const dropped = t.master.projects.filter((p) => !t.cv.projects.some((x) => x.id === p.id)).map((p) => p.title);

  return (
    <div className="owner-tailor">
      <h4>Review before you download</h4>
      <p className="caption">Only reordered and reworded from your real CV. Anything that added facts was rejected automatically.</p>
      {t.cv.summary !== t.master.summary && (
        <Diff where="Summary" before={t.master.summary} after={t.cv.summary} />
      )}
      <div className="owner-diff"><b>Skills order</b><div className="caption">{t.cv.skills.slice(0, 12).join(", ")}…</div></div>
      {changed.map((c, i) => <Diff key={i} {...c} />)}
      {dropped.length > 0 && <div className="owner-diff"><b>Projects left out for this role</b><div className="caption">{dropped.join(", ")}</div></div>}
      {t.warnings.length > 0 && (
        <div className="owner-warn"><b>Rewrites rejected</b><ul>{t.warnings.map((w) => <li key={w}>{w}</li>)}</ul></div>
      )}
      {t.gaps.length > 0 && (
        <div className="owner-warn"><b>Gaps the job asks for (don't claim these; mention honestly or learn them)</b><ul>{t.gaps.map((g) => <li key={g}>{g}</li>)}</ul></div>
      )}
      {Object.keys(t.answers).length > 0 && (
        <div className="owner-answers">
          <b>Draft answers for the application form</b>
          {Object.entries(t.answers).map(([k, v]) => (
            <div key={k} className="owner-answer">
              <div className="caption">{k.replace(/_/g, " ")}</div>
              <p>{v}</p>
              <button type="button" className="btn btn-ghost" onClick={() => navigator.clipboard?.writeText(v)}>Copy</button>
            </div>
          ))}
        </div>
      )}
      <div className="owner-btns">
        <button type="button" className="btn btn-ink btn-sm" onClick={() => ownerApi.pdf(a.id, "tailored", filename)}>Download tailored CV (PDF)</button>
        <button type="button" className="btn btn-ghost" onClick={run}>Regenerate</button>
      </div>
    </div>
  );
}

function Diff({ where, before, after }: { where: string; before: string; after: string }) {
  return (
    <div className="owner-diff">
      <b>{where}</b>
      <div className="owner-before">{before}</div>
      <div className="owner-after">{after}</div>
    </div>
  );
}

function closest(text: string, options: string[]): string {
  const words = new Set(text.toLowerCase().split(/\W+/));
  let best = options[0] ?? "", score = -1;
  for (const o of options) {
    const s = o.toLowerCase().split(/\W+/).filter((w) => words.has(w)).length;
    if (s > score) { best = o; score = s; }
  }
  return best;
}

// ---------------------------------------------------------------- tracker

const STATUSES = ["applied", "assessment", "interview", "offer", "rejected", "ghosted", "queued"];
const PIPELINE: [string, string][] = [["applied", "Applied"], ["assessment", "Assessment"], ["interview", "Interview"],
  ["offer", "Offer"], ["rejected", "Rejected"], ["ghosted", "Ghosted"]];
const KIND_LABEL: Record<string, string> = { applied: "Confirmation", assessment: "Assessment", interview: "Interview invite",
  offer: "Offer", rejected: "Rejection" };

function TrackerView({ items, counts, onPatch, onReload }: {
  items: OwnerApp[]; counts: Record<string, number>;
  onPatch: (a: OwnerApp, b: { status?: string; notes?: string; follow_up_days?: number }) => void; onReload: () => void;
}) {
  const [filter, setFilter] = useState<string | null>(null);
  const [q, setQ] = useState("");
  const [adding, setAdding] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const needle = q.trim().toLowerCase();
  const shown = items.filter((a) => (!filter || a.status === filter)
    && (!needle || `${a.job?.company} ${a.job?.title} ${a.notes ?? ""}`.toLowerCase().includes(needle)));
  const remove = async (a: OwnerApp) => {
    if (!confirm(`Remove ${a.job?.company} from the tracker?`)) return;
    try { await ownerApi.remove(a.id); onReload(); } catch (e) { setErr((e as Error).message); }
  };
  return (
    <div className="owner-list">
      <MailPanel onSynced={onReload} />
      <div className="tracker-pipeline" role="group" aria-label="Filter by status">
        {PIPELINE.map(([k, label]) => (
          <button key={k} type="button" className={`tracker-stage s-${k}${filter === k ? " on" : ""}`} aria-pressed={filter === k}
            onClick={() => setFilter(filter === k ? null : k)}>
            <b>{counts[k] ?? 0}</b><span>{label}</span>
          </button>
        ))}
      </div>
      <div className="tracker-tools">
        <input className="owner-notes" style={{ flex: 1, margin: 0 }} value={q} onChange={(e) => setQ(e.target.value)}
          placeholder="Search company, role or notes" aria-label="Search applications" />
        <button type="button" className="btn btn-ghost" onClick={() => setAdding((v) => !v)}>{adding ? "Close" : "+ Add application"}</button>
      </div>
      {adding && <AddApplication onAdded={() => { setAdding(false); onReload(); }} />}
      {err && <p className="owner-err" role="alert">{err}</p>}
      {shown.length === 0 && (
        <div className="empty">{items.length === 0
          ? "Nothing tracked yet. Mark roles as applied from the queue, add one by hand, or sync your email."
          : "No applications match this filter."}</div>
      )}
      {shown.map((a) => <TrackerRow key={a.id} a={a} onPatch={(b) => onPatch(a, b)} onRemove={a.job_id == null ? () => remove(a) : undefined} />)}
    </div>
  );
}

function MailPanel({ onSynced }: { onSynced: () => void }) {
  const [st, setSt] = useState<MailStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  useEffect(() => { ownerApi.mail().then(setSt).catch(() => setSt(null)); }, []);
  const sync = async () => {
    setBusy(true); setMsg(null);
    try {
      const r = await ownerApi.mailSync();
      setMsg(`Read ${r.job_mails ?? 0} job emails: ${r.updated ?? 0} status changes, ${r.created ?? 0} new applications found.`);
      setSt(await ownerApi.mail());
      onSynced();
    } catch (e) { setMsg((e as Error).message); } finally { setBusy(false); }
  };
  if (!st) return null;
  const last = st.last_sync;
  return (
    <section className="owner-scrape">
      <div style={{ minWidth: 0 }}>
        <b>Email sync</b>
        <div className="caption">
          {!st.configured ? "Off. Add GRADIENT_SMTP_USER and GRADIENT_SMTP_PASSWORD (a Gmail app password) on Render, and turn on IMAP in Gmail settings."
            : last ? (last.ok ? `Last checked ${timeAgo(last.at)}: ${last.job_mails ?? 0} job emails, ${last.updated ?? 0} updates, ${last.created ?? 0} new.`
              : `Last try ${timeAgo(last.at)} failed: ${last.reason}`)
            : "Reads job emails (confirmations, tests, interviews, rejections) and updates statuses. Runs after every sweep."}
        </div>
        {msg && <div className="caption" role="status">{msg}</div>}
      </div>
      {st.configured && <button type="button" className="btn btn-ghost" onClick={sync} disabled={busy}>{busy ? "Reading inbox…" : "Sync email now"}</button>}
    </section>
  );
}

function AddApplication({ onAdded }: { onAdded: () => void }) {
  const [f, setF] = useState({ company: "", title: "", url: "", status: "applied", applied_on: new Date().toISOString().slice(0, 10) });
  const [err, setErr] = useState<string | null>(null);
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    try {
      await ownerApi.add({ company: f.company, title: f.title || undefined, url: f.url || undefined, status: f.status, applied_on: f.applied_on || undefined });
      onAdded();
    } catch (x) { setErr((x as Error).message); }
  };
  const set = (k: keyof typeof f) => (e: { target: { value: string } }) => setF({ ...f, [k]: e.target.value });
  return (
    <form className="owner-card tracker-add" onSubmit={submit}>
      <input required value={f.company} onChange={set("company")} placeholder="Company" aria-label="Company" />
      <input value={f.title} onChange={set("title")} placeholder="Role" aria-label="Role" />
      <input value={f.url} onChange={set("url")} placeholder="Job link (optional)" aria-label="Job link" type="url" />
      <select value={f.status} onChange={set("status")} aria-label="Status">
        {PIPELINE.map(([k, label]) => <option key={k} value={k}>{label}</option>)}
      </select>
      <input type="date" value={f.applied_on} onChange={set("applied_on")} aria-label="Applied on" />
      <button type="submit" className="btn">Add</button>
      {err && <p className="owner-err" role="alert">{err}</p>}
    </form>
  );
}

function TrackerRow({ a, onPatch, onRemove }: {
  a: OwnerApp; onPatch: (b: { status?: string; notes?: string; follow_up_days?: number }) => void; onRemove?: () => void;
}) {
  const [notes, setNotes] = useState(a.notes ?? "");
  const [open, setOpen] = useState(false);
  const j = a.job;
  const due = a.follow_up_at && new Date(a.follow_up_at).getTime() < Date.now() && a.status === "applied";
  const emails = a.emails ?? [];
  return (
    <article className="owner-card owner-row">
      <div style={{ flex: 1, minWidth: 0 }}>
        {j?.id ? <Link to={`/jobs/${j.id}`} className="owner-title">{j.title}</Link>
          : j?.url ? <a href={j.url} target="_blank" rel="noreferrer" className="owner-title">{j.title}</a>
            : <b className="owner-title">{j?.title ?? "Job removed"}</b>}
        {a.origin !== "queue" && <span className="tracker-origin">{a.origin === "email" ? "from email" : "added by you"}</span>}
        <div className="caption">
          {j?.company} · applied {a.applied_at ? timeAgo(a.applied_at) : "-"}
          {a.follow_up_at && a.status === "applied" && (due ? <b className="owner-due"> · follow up now</b> : ` · follow up ${new Date(a.follow_up_at).toLocaleDateString()}`)}
        </div>
        {emails.length > 0 && (
          <button type="button" className="tracker-mail" onClick={() => setOpen((v) => !v)} aria-expanded={open}>
            <span className={`tracker-dot s-${emails[0].kind}`} /> {KIND_LABEL[emails[0].kind] ?? emails[0].kind} email {timeAgo(emails[0].at)}
            {emails.length > 1 && ` · ${emails.length} emails`} {open ? "▴" : "▾"}
          </button>
        )}
        {open && (
          <ul className="tracker-mails">
            {emails.map((m, i) => <li key={i}><span className={`tracker-dot s-${m.kind}`} /> <b>{KIND_LABEL[m.kind] ?? m.kind}</b> · {m.subject} <span className="caption">({timeAgo(m.at)})</span></li>)}
          </ul>
        )}
        <input className="owner-notes" value={notes} placeholder="Notes: recruiter name, referral, round…" onChange={(e) => setNotes(e.target.value)} onBlur={() => notes !== (a.notes ?? "") && onPatch({ notes })} aria-label="Notes" />
      </div>
      <div className="owner-row-side">
        <select value={a.status} onChange={(e) => onPatch({ status: e.target.value })} aria-label="Status">
          {STATUSES.map((s) => <option key={s} value={s}>{s}</option>)}
        </select>
        {a.status === "applied" && <button type="button" className="btn btn-ghost" onClick={() => onPatch({ follow_up_days: 7 })}>Followed up</button>}
        {onRemove && <button type="button" className="btn btn-ghost" onClick={onRemove}>Remove</button>}
      </div>
    </article>
  );
}

// ---------------------------------------------------------------- cold-email log

const OUTREACH_STATUSES = ["sent", "replied", "call", "no-reply", "bounced"];

const PLAYBOOK: [string, string][] = [
  ["Founder, just funded", "Hi [first name], congrats on the [round]. I [one concrete result with a number]. I'd like to help [product] with [one specific ML problem you noticed]. Worth a 15-minute chat this week or next?"],
  ["Hiring manager, open role", "Hi [first name], I read [their post/talk/repo] and [one honest reaction or question]. I [two short proofs]. I applied for [role]: would you be up for a quick call this week or next?"],
  ["Under 40 words, no links", "Hi [first name], I've been building [relevant thing] and have two ideas for [their ML feature]. Can I send them over?"],
  ["Referral DM to an engineer", "Hey [first name], I'm applying for [role link] on your team. I [one matching proof]. Would you be open to submitting me as a referral? Happy to send a 3-line blurb you can paste."],
  ["Reply to a hiring post", "Hi [first name], saw your post about [role]. I [one proof matching what they asked for]. [One question about the role]. Can I send my details?"],
  ["Follow-up (once, day 5)", "Bumping this in case it got buried. [One new thing: a small demo, a shipped update, an idea for them.]"],
];

function Playbook() {
  const [copied, setCopied] = useState<number | null>(null);
  return (
    <details className="owner-card playbook">
      <summary><b>How to write it</b> <span className="caption">2-4 sentences, one small ask, real proof, your own words. Follow up once.</span></summary>
      <ul className="caption playbook-rules">
        <li>Write to the founder or hiring manager, not recruiters. Ask for a chat "this week or next", not a job.</li>
        <li>Personalise only with things you actually read. No resume attachment: link one thing you built.</li>
        <li>Brackets are for you to fill. Don't send AI-written text; it's obvious and it kills replies.</li>
      </ul>
      {PLAYBOOK.map(([title, text], i) => (
        <div key={title} className="playbook-item">
          <div><b>{title}</b><p>{text}</p></div>
          <button type="button" className="btn btn-ghost" onClick={() => { navigator.clipboard?.writeText(text); setCopied(i); }}>{copied === i ? "Copied" : "Copy"}</button>
        </div>
      ))}
    </details>
  );
}

function OutreachLog() {
  const [d, setD] = useState<{ items: OutreachItem[]; today: number; target: number; reply_rate: number | null } | null>(null);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => { outreachApi.list().then(setD).catch((e) => setErr(e.message)); }, []);
  const patch = async (o: OutreachItem, body: { status?: string; notes?: string }) => {
    try {
      const next = await outreachApi.update(o.id, body);
      setD((x) => x && { ...x, items: x.items.map((i) => (i.id === o.id ? next : i)) });
    } catch (e) { setErr((e as Error).message); }
  };
  if (err) return <p className="owner-err">{err}</p>;
  if (!d) return <p className="muted">Loading…</p>;
  const pct = Math.min(100, (d.today / d.target) * 100);
  return (
    <div className="owner-list">
      <section className="owner-scrape">
        <div>
          <b>{d.today} of {d.target} cold emails today</b>
          <div className="caption">
            Short, direct, in your own words. Log each one from <Link to="/funded">Funded</Link> or <Link to="/hiring-posts">Hiring posts</Link>.
            {d.reply_rate != null && ` Reply rate so far: ${d.reply_rate}%.`}
          </div>
          <div className="owner-bar"><span style={{ width: `${pct}%` }} /></div>
        </div>
      </section>
      <Playbook />
      {d.items.length === 0 && <div className="empty">No emails logged yet.</div>}
      {d.items.map((o) => (
        <article key={o.id} className="owner-card owner-row">
          <div style={{ minWidth: 0 }}>
            <b>{o.person}</b> <span className="caption">at {o.company}</span>
            <div className="caption">{o.email ?? "no email saved"} · {o.kind} · {timeAgo(o.created_at)}</div>
            <input className="owner-notes" defaultValue={o.notes ?? ""} placeholder="What you sent, their reply…" aria-label="Notes"
              onBlur={(e) => e.target.value !== (o.notes ?? "") && patch(o, { notes: e.target.value })} />
          </div>
          <div className="owner-row-side">
            <select value={o.status} onChange={(e) => patch(o, { status: e.target.value })} aria-label="Status">
              {OUTREACH_STATUSES.map((s) => <option key={s} value={s}>{s}</option>)}
            </select>
          </div>
        </article>
      ))}
    </div>
  );
}
