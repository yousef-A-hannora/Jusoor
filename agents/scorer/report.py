"""Human-readable Markdown & standalone HTML Glass-Box XAI report renderers for Agent 5 (Need Scorer)."""

from __future__ import annotations

import html

from agents.scorer.schemas import ScorerResponse


def render_markdown_report(response: ScorerResponse) -> str:
    """Render an auditable Markdown report with Shapley waterfall tables, citations, and counterfactuals."""
    run = response.run
    s = run.summary
    t = run.telemetry
    c = run.credits
    credits_str = (
        f"used `{c.used}` / `{c.allocated}` (remaining `{c.remaining}`, golden_only=`{c.golden_only}`)"
        if c.allocated is not None
        else f"used `{c.used}` (unlimited, golden_only=`{c.golden_only}`)"
    )
    lines: list[str] = [
        f"# Need Scorer Report — {run.profile_company}",
        "",
        f"- **Run ID:** `{run.run_id}`",
        f"- **Generated:** `{run.generated_at}`",
        f"- **Mode:** `{run.mode}` | **Language:** `{run.output_language}` | **Weights:** `{run.weight_profile_version}`",
        (
            f"- **Summary:** received `{s.get('received', 0)}` | scored `{s.get('scored', 0)}` | "
            f"skipped `{s.get('skipped', 0)}` | hot `{s.get('hot', 0)}` | "
            f"warm `{s.get('warm', 0)}` | later `{s.get('later', 0)}`"
        ),
        f"- **Golden Credits:** {credits_str}",
        (
            f"- **Telemetry:** `{t.duration_seconds:.3f}s` total (`{t.seconds_per_lead:.3f}s`/lead) | "
            f"SearXNG `{t.searxng_queries}` queries (`{t.searxng_cache_hits}` cached) | "
            f"LLM `{t.llm_calls}` calls (`{t.llm_total_tokens}` tokens, `${t.estimated_cost_usd:.5f}`)"
        ),
        *(
            [
                (
                    f"- **Source URL Validation:** checked `{t.urls_checked}` | ok `{t.urls_valid}` | "
                    f"repaired `{t.urls_repaired}` | bot-blocked `{t.urls_bot_blocked}` | dropped `{t.urls_dropped}`"
                )
            ]
            if t.urls_checked > 0
            else []
        ),
        "",
        "---",
        "",
    ]

    if not response.leads:
        lines.append("_No eligible leads were scored in this run._")
        lines.append("")
    else:
        for lead in response.leads:
            b = lead.breakdown
            x = lead.xai
            lines.extend(
                [
                    f"## #{lead.rank} · {lead.company_name} — **{lead.need_score}/100** (`{lead.band.upper()}` · confidence `{lead.score_confidence}`)",
                    "",
                    f"- **Why now:** {lead.why_now}",
                    f"- **Pitch angle:** {lead.pitch_angle}",
                    (
                        f"- **Breakdown:** Product Fit `{b.product_fit}` · Timing `{b.timing}` · "
                        f"Size `{b.size}` · Reachability `{b.reachability}` · "
                        f"Confidence `{b.confidence}` · Negative `{b.negative}`"
                    ),
                    f"- **Contrastive rank note:** {x.contrastive_note}",
                    (
                        f"- **Contact (company only):** "
                        f"phone={lead.contact.phone or '—'} | "
                        f"email={lead.contact.email or '—'} | "
                        f"website={lead.contact.website or '—'}"
                    ),
                    "",
                    "### Glass-Box XAI Attribution",
                    "",
                    f"Base score `{x.base_score:.1f}` → Raw score `{x.raw_score:.1f}` → Final score **`{x.final_score}`** "
                    f"(dropped unverified claims: `{x.dropped_unverified_claims}`).",
                    "",
                    "| Feature | Points | Baseline | Δ vs Base | Recency | Rationale |",
                    "|---|---:|---:|---:|---:|---|",
                ]
            )
            for fc in x.feature_contributions:
                rec = f"{fc.recency_weight:.2f}" if fc.recency_weight is not None else "—"
                lines.append(
                    f"| `{fc.feature}` | {fc.points:.2f} | {fc.baseline_points:.2f} | {fc.shap_delta:+.2f} | {rec} | {fc.rationale} |"
                )
            lines.append("")

            if lead.reasons:
                lines.append("### Verified Evidence & Reasons")
                lines.append("")
                for r in lead.reasons:
                    dt = f" ({r.date})" if r.date else ""
                    lines.append(f"- [{r.category}]{dt} {r.text} — [source]({r.source_url})")
                lines.append("")

            if x.counterfactuals:
                lines.append("### How to Move Up (Counterfactuals)")
                lines.append("")
                for cf in x.counterfactuals:
                    lines.append(
                        f"- **To reach `{cf.target_band.upper()}` (+{cf.points_needed:.1f} pts):** "
                        + "; ".join(cf.actionable_changes)
                    )
                lines.append("")

            if lead.risks:
                lines.append("### Risks & Caveats")
                lines.append("")
                for risk in lead.risks:
                    lines.append(f"- {risk}")
                lines.append("")

            if x.missing_evidence:
                lines.append("### Missing Evidence")
                lines.append("")
                for m in x.missing_evidence:
                    lines.append(f"- {m}")
                lines.append("")

            lines.append("---")
            lines.append("")

    if response.skipped_leads:
        lines.append("## Skipped Leads (Eligibility / Credit Gate)")
        lines.append("")
        lines.append("| Company ID | Company Name | Status | Reason |")
        lines.append("|---|---|---|---|")
        for sk in response.skipped_leads:
            lines.append(f"| `{sk.company_id}` | {sk.company_name} | `{sk.status}` | {sk.reason} |")
        lines.append("")

    return "\n".join(lines)


def _esc(value: object) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _safe_href(url: object) -> str | None:
    from urllib.parse import urlparse

    s = ("" if url is None else str(url)).strip()
    if not s:
        return None
    parsed = urlparse(s)
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return s
    return None


def render_html_report(response: ScorerResponse) -> str:
    """Render a self-contained HTML5 Glass-Box XAI dashboard (no external CDNs, RTL/LTR aware, XSS-safe)."""
    run = response.run
    s = run.summary
    t = run.telemetry
    cr = run.credits
    is_ar = run.output_language == "ar"
    direction = "rtl" if is_ar else "ltr"
    lang_attr = "ar" if is_ar else "en"

    credit_val = (
        f"{cr.used} / {cr.allocated}" if cr.allocated is not None else f"{cr.used}"
    )
    credit_sub = (
        f"{'متاح: ' if is_ar else 'left: '}{cr.remaining}" if cr.allocated is not None else ("بدون حد" if is_ar else "unlimited")
    )
    if cr.golden_only:
        credit_sub += " · golden-only"

    lead_cards: list[str] = []
    for lead in response.leads:
        b = lead.breakdown
        x = lead.xai
        band_cls = f"band-{lead.band}"
        max_abs = max((abs(fc.points) for fc in x.feature_contributions), default=1.0) or 1.0

        bar_rows: list[str] = []
        for fc in x.feature_contributions:
            width_pct = min(100.0, (abs(fc.points) / max(max_abs, 20.0)) * 100.0)
            bar_cls = "bar-pos" if fc.points >= 0 else "bar-neg"
            rec_text = f"{fc.recency_weight:.2f}" if fc.recency_weight is not None else "—"
            bar_rows.append(
                f"""
                <tr>
                  <td class="mono">{_esc(fc.feature)}</td>
                  <td class="bar-cell">
                    <div class="bar-track">
                      <div class="bar-fill {bar_cls}" style="width:{width_pct:.1f}%"></div>
                    </div>
                  </td>
                  <td class="num">{fc.points:+.2f}</td>
                  <td class="num muted">{fc.shap_delta:+.2f}</td>
                  <td class="num muted">{_esc(rec_text)}</td>
                  <td class="muted">{_esc(fc.rationale)}</td>
                </tr>
                """
            )

        reasons_html = ""
        if lead.reasons:
            reason_parts: list[str] = []
            for r in lead.reasons:
                href = _safe_href(r.source_url)
                src_html = (
                    f'<a href="{_esc(href)}" target="_blank" rel="noopener noreferrer">source</a>'
                    if href
                    else f'<span class="muted">({_esc(r.source_url)})</span>'
                )
                reason_parts.append(
                    f'<li><span class="chip">{_esc(r.category)}</span>'
                    + (f' <span class="muted">({_esc(r.date)})</span>' if r.date else "")
                    + f' {_esc(r.text)} — {src_html}</li>'
                )
            items = "".join(reason_parts)
            reasons_html = f'<section><h4>{"الأدلة والمصادر الموثقة" if is_ar else "Verified Evidence &amp; Sources"}</h4><ul>{items}</ul></section>'

        cf_html = ""
        if x.counterfactuals:
            cf_items = "".join(
                f'<li><strong>{("للوصول إلى" if is_ar else "To reach")} {_esc(cf.target_band.upper())} (+{cf.points_needed:.1f} pts):</strong> '
                + _esc("; ".join(cf.actionable_changes))
                + "</li>"
                for cf in x.counterfactuals
            )
            cf_html = f'<section><h4>{"كيف يرتفع الترتيب (Counterfactuals)" if is_ar else "How to Move Up (Counterfactuals)"}</h4><ul>{cf_items}</ul></section>'

        risks_html = ""
        if lead.risks:
            r_items = "".join(f"<li>{_esc(risk)}</li>" for risk in lead.risks)
            risks_html = f'<section><h4>{"المخاطر والملاحظات" if is_ar else "Risks &amp; Caveats"}</h4><ul>{r_items}</ul></section>'

        contacts: list[str] = []
        if lead.contact.phone:
            contacts.append(f'<span class="chip mono">{_esc(lead.contact.phone)}</span>')
        if lead.contact.email:
            contacts.append(f'<span class="chip mono">{_esc(lead.contact.email)}</span>')
        if lead.contact.website:
            ws_href = _safe_href(lead.contact.website)
            if ws_href:
                contacts.append(f'<a class="chip mono" href="{_esc(ws_href)}" target="_blank" rel="noopener noreferrer">{_esc(lead.contact.website)}</a>')
            else:
                contacts.append(f'<span class="chip mono">{_esc(lead.contact.website)}</span>')
        contact_line = " ".join(contacts) if contacts else '<span class="muted">—</span>'

        lead_cards.append(
            f"""
            <article class="card lead-card">
              <div class="lead-header">
                <div>
                  <div class="lead-title">
                    <span class="rank">#{lead.rank}</span>
                    <h2>{_esc(lead.company_name)}</h2>
                    <span class="pill {band_cls}">{_esc(lead.band.upper())}</span>
                    <span class="pill conf">{_esc(lead.score_confidence)}</span>
                  </div>
                  <div class="muted small">{_esc(x.contrastive_note)}</div>
                </div>
                <div class="score-box {band_cls}">
                  <div class="score-num">{lead.need_score}</div>
                  <div class="score-denom">/100</div>
                </div>
              </div>

              <div class="meta-grid">
                <div><strong>{"لماذا الآن" if is_ar else "Why now"}:</strong> {_esc(lead.why_now)}</div>
                <div><strong>{"زاوية العرض" if is_ar else "Pitch angle"}:</strong> {_esc(lead.pitch_angle)}</div>
              </div>

              <div class="dim-strip">
                <span>Fit <b>{b.product_fit}</b></span>
                <span>Timing <b>{b.timing}</b></span>
                <span>Size <b>{b.size}</b></span>
                <span>Reach <b>{b.reachability}</b></span>
                <span>Conf <b>{b.confidence}</b></span>
                <span class="neg">Neg <b>{b.negative}</b></span>
              </div>

              <div class="contact-row"><strong>{"تواصل الشركة" if is_ar else "Company contact"}:</strong> {contact_line}</div>

              <section>
                <h4>{"تفكيك الدرجة (Glass-Box Shapley Waterfall)" if is_ar else "Glass-Box XAI Attribution (Shapley Waterfall)"}
                  <span class="muted small" style="font-weight:400;">
                    base {x.base_score:.1f} → raw {x.raw_score:.1f} → final {x.final_score} · dropped unverified: {x.dropped_unverified_claims}
                  </span>
                </h4>
                <div class="table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th>Feature</th>
                        <th>Contribution</th>
                        <th class="num">Points</th>
                        <th class="num">Δ vs Base</th>
                        <th class="num">Recency</th>
                        <th>Rationale</th>
                      </tr>
                    </thead>
                    <tbody>{''.join(bar_rows)}</tbody>
                  </table>
                </div>
              </section>

              {reasons_html}
              {cf_html}
              {risks_html}
            </article>
            """
        )

    skipped_section = ""
    if response.skipped_leads:
        sk_rows = "".join(
            f"<tr><td class='mono'>{_esc(sk.company_id)}</td><td>{_esc(sk.company_name)}</td>"
            f"<td><span class='chip'>{_esc(sk.status)}</span></td><td>{_esc(sk.reason)}</td></tr>"
            for sk in response.skipped_leads
        )
        skipped_section = f"""
        <article class="card">
          <h3>{"الشركات المستبعدة (بوابة الأهلية والرصيد)" if is_ar else "Skipped Leads (Eligibility / Credit Gate)"}</h3>
          <div class="table-wrap">
            <table>
              <thead><tr><th>Company ID</th><th>Company Name</th><th>Status</th><th>Reason</th></tr></thead>
              <tbody>{sk_rows}</tbody>
            </table>
          </div>
        </article>
        """

    return f"""<!DOCTYPE html>
<html lang="{lang_attr}" dir="{direction}">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Jusoor Need Scorer — {_esc(run.profile_company)}</title>
  <style>
    :root {{
      --bg: #f6f7f9;
      --card: #ffffff;
      --border: #e2e6ec;
      --text: #17202a;
      --muted: #5d6b7c;
      --hot-bg: #dcfce7;
      --hot-fg: #166534;
      --warm-bg: #fef3c7;
      --warm-fg: #92400e;
      --later-bg: #e5e7eb;
      --later-fg: #374151;
      --pos: #16a34a;
      --neg: #dc2626;
      --accent: #2563eb;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #0f1419;
        --card: #171e26;
        --border: #2a3441;
        --text: #edf2f7;
        --muted: #98a6b5;
        --hot-bg: #14532d;
        --hot-fg: #bbf7d0;
        --warm-bg: #78350f;
        --warm-fg: #fde68a;
        --later-bg: #2a3441;
        --later-fg: #d1d5db;
        --pos: #22c55e;
        --neg: #ef4444;
        --accent: #60a5fa;
      }}
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 24px 16px 48px;
      background: var(--bg);
      color: var(--text);
      font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
      font-size: 14px;
      line-height: 1.5;
    }}
    .container {{ max-width: 1080px; margin: 0 auto; display: flex; flex-direction: column; gap: 16px; }}
    header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-end; gap: 8px; }}
    header h1 {{ margin: 0; font-size: 22px; }}
    .kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(145px, 1fr)); gap: 10px; }}
    .kpi {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; }}
    .kpi-label {{ font-size: 12px; color: var(--muted); }}
    .kpi-value {{ font-size: 20px; font-weight: 700; margin-top: 2px; }}
    .kpi-sub {{ font-size: 11px; color: var(--muted); margin-top: 2px; }}
    .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 18px; }}
    .lead-card {{ display: flex; flex-direction: column; gap: 12px; }}
    .lead-header {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap; }}
    .lead-title {{ display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
    .lead-title h2 {{ margin: 0; font-size: 18px; }}
    .rank {{ font-weight: 700; color: var(--accent); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }}
    .score-box {{ min-width: 72px; text-align: center; padding: 8px 12px; border-radius: 10px; display: flex; align-items: baseline; justify-content: center; gap: 2px; }}
    .score-num {{ font-size: 24px; font-weight: 800; line-height: 1; }}
    .score-denom {{ font-size: 12px; opacity: 0.75; }}
    .band-hot {{ background: var(--hot-bg); color: var(--hot-fg); }}
    .band-warm {{ background: var(--warm-bg); color: var(--warm-fg); }}
    .band-later {{ background: var(--later-bg); color: var(--later-fg); }}
    .pill {{ display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; }}
    .pill.conf {{ background: transparent; border: 1px solid var(--border); color: var(--muted); font-weight: 600; }}
    .chip {{ display: inline-block; padding: 2px 7px; border-radius: 6px; font-size: 12px; border: 1px solid var(--border); text-decoration: none; color: var(--text); }}
    .meta-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 10px; background: var(--bg); padding: 10px 12px; border-radius: 8px; }}
    .dim-strip {{ display: flex; flex-wrap: wrap; gap: 12px; font-size: 12px; color: var(--muted); }}
    .dim-strip b {{ color: var(--text); }}
    .dim-strip .neg b {{ color: var(--neg); }}
    .contact-row {{ display: flex; flex-wrap: wrap; gap: 6px; align-items: center; font-size: 13px; }}
    section h4 {{ margin: 0 0 6px; font-size: 13px; display: flex; flex-wrap: wrap; justify-content: space-between; gap: 6px; }}
    section ul {{ margin: 0; padding-inline-start: 18px; display: flex; flex-direction: column; gap: 4px; }}
    .table-wrap {{ overflow-x: auto; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
    th, td {{ padding: 6px 8px; border-bottom: 1px solid var(--border); text-align: start; vertical-align: middle; }}
    th {{ color: var(--muted); font-weight: 600; white-space: nowrap; }}
    .num {{ text-align: end; font-variant-numeric: tabular-nums; white-space: nowrap; }}
    .bar-cell {{ width: 150px; min-width: 110px; }}
    .bar-track {{ width: 100%; height: 8px; background: var(--bg); border-radius: 999px; overflow: hidden; }}
    .bar-fill {{ height: 100%; border-radius: 999px; }}
    .bar-pos {{ background: var(--pos); }}
    .bar-neg {{ background: var(--neg); }}
    .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }}
    .muted {{ color: var(--muted); }}
    .small {{ font-size: 12px; }}
    a {{ color: var(--accent); }}
    h3 {{ margin: 0 0 10px; font-size: 15px; }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div>
        <h1>Jusoor · Need Scorer XAI Report — {_esc(run.profile_company)}</h1>
        <div class="muted small mono">run={_esc(run.run_id)} · mode={_esc(run.mode)} · weights={_esc(run.weight_profile_version)} · generated={_esc(run.generated_at)}</div>
      </div>
    </header>

    <div class="kpi-grid">
      <div class="kpi">
        <div class="kpi-label">{"تم التقييم" if is_ar else "Scored Leads"}</div>
        <div class="kpi-value">{s.get('scored', 0)} / {s.get('received', 0)}</div>
        <div class="kpi-sub">{"مستبعد: " if is_ar else "skipped: "}{s.get('skipped', 0)}</div>
      </div>
      <div class="kpi">
        <div class="kpi-label">Hot / Warm / Later</div>
        <div class="kpi-value">{s.get('hot', 0)} · {s.get('warm', 0)} · {s.get('later', 0)}</div>
        <div class="kpi-sub">≥75 / 50–74 / &lt;50</div>
      </div>
      <div class="kpi">
        <div class="kpi-label">{"الرصيد الذهبي" if is_ar else "Golden Credits"}</div>
        <div class="kpi-value">{_esc(credit_val)}</div>
        <div class="kpi-sub">{_esc(credit_sub)}</div>
      </div>
      <div class="kpi">
        <div class="kpi-label">{"الزمن" if is_ar else "Latency"}</div>
        <div class="kpi-value">{t.duration_seconds:.2f}s</div>
        <div class="kpi-sub">{t.seconds_per_lead:.3f}s / lead</div>
      </div>
      <div class="kpi">
        <div class="kpi-label">{"الاستدعاءات والتكلفة" if is_ar else "LLM &amp; Search"}</div>
        <div class="kpi-value">{t.llm_total_tokens} tok</div>
        <div class="kpi-sub">{t.llm_calls} LLM · {t.searxng_queries} SearXNG · ${t.estimated_cost_usd:.4f}</div>
      </div>
      {(
          f'<div class="kpi">'
          f'<div class="kpi-label">{"فحص المصادر (URLs)" if is_ar else "Source URLs"}</div>'
          f'<div class="kpi-value">{t.urls_valid + t.urls_repaired + t.urls_bot_blocked} / {t.urls_checked}</div>'
          f'<div class="kpi-sub">ok {t.urls_valid} · fixed {t.urls_repaired} · 403/429 {t.urls_bot_blocked} · drop {t.urls_dropped}</div>'
          f'</div>'
      ) if t.urls_checked > 0 else ''}
    </div>

    {''.join(lead_cards) if lead_cards else '<article class="card muted">No eligible leads were scored in this run.</article>'}
    {skipped_section}
  </div>
</body>
</html>
"""
