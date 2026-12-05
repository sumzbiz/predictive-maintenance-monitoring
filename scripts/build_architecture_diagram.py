"""Draw docs/img/architecture.svg, the architecture diagram in the README.

Run: python scripts/build_architecture_diagram.py (no dependencies; edit the boxes, re-run).
"""

import sys
from html import escape

W, H = 1280, 740
BG, PANEL, EDGE = "#081624", "#0f2335", "#1d3a52"
INK, MUTED = "#eef4f8", "#8fa6b8"
DATA, ALERT, FIX, STORM = "#8fd8ff", "#ffb347", "#5eead4", "#ff5468"
FONT = "Segoe UI, Helvetica Neue, Arial, sans-serif"
out = []


def t(x, y, s, size=12, color=MUTED, weight=400, anchor="start"):
    out.append(
        f'<text x="{x}" y="{y}" font-size="{size}" fill="{color}" font-weight="{weight}" text-anchor="{anchor}">{escape(s)}</text>'  # noqa: E501 (one SVG element per line reads best)
    )


def box(x, y, w, h, title, lines=(), tag=None, accent=None, chips=()):
    stroke = accent or EDGE
    out.append(
        f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="12" fill="{PANEL}" stroke="{stroke}" stroke-width="{1.6 if accent else 1}"/>'  # noqa: E501 (one SVG element per line reads best)
    )
    yy = y + 24
    if tag:
        t(x + 14, yy - 2, tag, 10.5, accent or MUTED, 600)
        yy += 17
    t(x + 14, yy, title, 15, INK, 600)
    yy += 19
    for ln in lines:
        t(x + 14, yy, ln, 12, MUTED)
        yy += 16
    yy += 4
    for label, color in chips:
        out.append(
            f'<rect x="{x + 12}" y="{yy - 13}" width="{w - 24}" height="21" rx="6" fill="{color}" fill-opacity="0.1" stroke="{color}" stroke-opacity="0.45"/>'  # noqa: E501 (one SVG element per line reads best)
        )
        t(x + 22, yy + 1.5, label, 11.5, INK)
        yy += 26


def arrow(points, color, label=None, lx=None, ly=None, dashed=False, anchor="middle", head=True):
    d = " ".join(f"{'M' if i == 0 else 'L'}{px},{py}" for i, (px, py) in enumerate(points))
    dash = ' stroke-dasharray="6 5"' if dashed else ""
    marker = f' marker-end="url(#h{color[1:]})"' if head else ""
    out.append(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="1.8"{dash}{marker}/>')
    if label:
        t(lx, ly, label, 11, color, 500, anchor)


def dot(x, y, color):
    out.append(f'<circle cx="{x}" cy="{y}" r="3" fill="{color}"/>')


# ---- frame and title
out.append(f'<rect width="{W}" height="{H}" rx="18" fill="{BG}"/>')
t(40, 50, "PMIMS: how a failure is predicted and prevented", 22, INK, 600)
t(
    40,
    74,
    "Everything except the live site runs on one PC with Docker Compose. Failure tests only ever run on the copy.",  # noqa: E501 (one SVG element per line reads best)
    13,
    MUTED,
)
for x, label in [
    (40, "1  Watch"),
    (400, "2  Collect"),
    (710, "3  Predict"),
    (1020, "4  Warn and fix"),
]:
    t(x, 112, label, 13, DATA, 600)

# ---- 1 watch: the two CLIENS hosts
box(
    40,
    130,
    290,
    190,
    "CLIENS live site",
    ["EC2 t3.small, only watched, never tested"],
    tag="AWS  ap-south-1",
    accent="#6c8aa3",
    chips=[
        ("Caddy  >  FastAPI  >  PostGIS", DATA),
        ("node-exporter  +  cAdvisor", DATA),
        ("metrics gateway on 127.0.0.1 only", DATA),
    ],
)
box(
    40,
    345,
    290,
    215,
    "CLIENS production copy",
    ["same code, capped like a t3.small"],
    tag="THIS PC",
    accent="#6c8aa3",
    chips=[
        ("Caddy  >  API  >  PostGIS", DATA),
        ("metrics gateway :9180", DATA),
        ("chaos toolkit: 4 failure tests", STORM),
    ],
)
t(54, 528, "memory leak, CPU overload, crash, web down:", 11.5, MUTED)
t(54, 544, "each run is labelled training data", 11.5, MUTED)

# ---- 2 collect
box(400, 130, 240, 70, "cliens-tunnel", ["SSM port forwarding, no open port"])
box(
    400,
    240,
    240,
    230,
    "Prometheus",
    ["scrapes both hosts every 15 s"],
    chips=[
        ("recording rules: same series", DATA),
        ("alert rules: predictive", ALERT),
        ("alert rules: classic baseline", ALERT),
    ],
)
t(414, 412, "Both hosts become the same", 12, MUTED)
t(414, 428, "normalised series, so one", 12, MUTED)
t(414, 444, "model serves both.", 12, MUTED)
box(400, 495, 240, 65, "Blackbox prober", ["checks both sites like a visitor"])

# ---- 3 predict
box(710, 130, 240, 70, "MLflow registry", ["weekly retrain, promoted only if better"])
box(
    710,
    240,
    240,
    190,
    "ML service (FastAPI)",
    ["every 30 s: 35 min of history > features"],
    chips=[
        ("IsolationForest: anomaly score", DATA),
        ("Holt trend: time to exhaustion", DATA),
        ("RandomForest: failure in 30 min", DATA),
        ("drift guard", DATA),
    ],
)

# ---- 4 warn and fix
box(
    1020,
    130,
    220,
    85,
    "Alertmanager",
    ["fires after 2 min (4 evaluations)", "groups, inhibits duplicates"],
)
box(
    1020,
    245,
    220,
    70,
    "Slack / Telegram",
    ["host, reason, confidence,", "predicted time, suggested action"],
)
box(
    1020,
    345,
    220,
    215,
    "Remediation service",
    ["acts only on approved hosts"],
    chips=[
        ("allowlist of 4 actions", FIX),
        ("dry-run by default", FIX),
        ("cooldown + hourly limit", FIX),
        ("audit log of every decision", FIX),
    ],
)

# ---- arrows: data
arrow([(330, 165), (396, 165)], DATA, "SSM", 363, 158)
arrow([(520, 200), (520, 236)], DATA)
arrow([(330, 400), (396, 400)], DATA, "metrics", 363, 393)
arrow([(520, 495), (520, 474)], DATA)
arrow([(400, 528), (334, 528)], DATA, "HTTP", 367, 521, dashed=True)
arrow([(640, 285), (706, 285)], DATA, "history", 673, 278)
arrow([(710, 385), (644, 385)], DATA, "pmims_*", 677, 378)
arrow([(830, 240), (830, 204)], DATA)
t(838, 225, "model", 11, DATA, 500)
# ---- arrows: alerts
arrow([(640, 452), (985, 452), (985, 172), (1016, 172)], ALERT, "alert fires", 812, 445)
arrow([(1130, 215), (1130, 241)], ALERT)
arrow(
    [(1240, 172), (1262, 172), (1262, 452), (1244, 452)], ALERT, "webhook", 1256, 334, anchor="end"
)
# ---- arrows: fixes back to the sites
arrow(
    [(1130, 560), (1130, 590), (20, 590), (20, 290), (36, 290)],
    FIX,
    "fix the live site: SSM Run Command, fixed commands",
    580,
    583,
    head=True,
)
arrow([(20, 500), (36, 500)], FIX)
dot(20, 500, FIX)
t(48, 581, "fix the copy: Docker API, fixed containers", 11, FIX, 500)

# ---- 5 see
t(40, 630, "5  See and audit", 13, DATA, 600)
for i, (title, sub) in enumerate(
    [
        ("Mission Control :8090", "the forecast map in plain English"),
        ("Grafana", "dashboards as code"),
        ("Loki + Promtail", "logs and the remediation audit"),
        ("GitHub Actions CI", "lint, tests, rules, Trivy, gitleaks"),
    ]
):
    x = 40 + i * 305
    out.append(
        f'<rect x="{x}" y="645" width="285" height="58" rx="12" fill="{PANEL}" stroke="{EDGE}"/>'
    )
    t(x + 14, 669, title, 14, INK, 600)
    t(x + 14, 688, sub, 12, MUTED)

# ---- legend
for i, (label, color, _dashed) in enumerate(
    [
        ("metrics and predictions", DATA, False),
        ("alerts", ALERT, False),
        ("automatic fixes", FIX, False),
    ]
):
    x = 760 + i * 170
    out.append(
        f'<line x1="{x}" y1="626" x2="{x + 26}" y2="626" stroke="{color}" stroke-width="2"/>'
    )
    t(x + 34, 630, label, 11.5, MUTED)

defs = "".join(
    f'<marker id="h{c[1:]}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{c}"/></marker>'  # noqa: E501 (one SVG element per line reads best)
    for c in (DATA, ALERT, FIX)
)
svg = (
    f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" font-family="{FONT}" role="img" '  # noqa: E501 (one SVG element per line reads best)
    f'aria-label="PMIMS architecture: the CLIENS live site and its production copy are watched by Prometheus; the ML service predicts failures; '  # noqa: E501 (one SVG element per line reads best)
    f'Alertmanager sends warnings and calls the remediation service, which fixes the sites">'
    f"<title>PMIMS architecture</title><defs>{defs}</defs>" + "".join(out) + "</svg>\n"
)
target = sys.argv[1] if len(sys.argv) > 1 else "docs/img/architecture.svg"
with open(target, "w", encoding="utf-8", newline="\n") as f:
    f.write(svg)
print("written", len(svg))
