import json
import math
import os
import time
import urllib.request
import urllib.error
import webbrowser

import folium
from flask import Flask, jsonify, render_template_string, request

# === GEMINI AI CONFIG ===
# Set GEMINI_API_KEY in your operating system environment; never hard-code or commit it.
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = "gemini-3.5-flash-lite"  # Fixed explicitly to prevent an old environment override
AI_TIMEOUT_S = 20.0

def _has_gemini_key() -> bool:
    return bool(GEMINI_API_KEY)

# === MAP & ALERT CONFIG ===
Notify = "MappaAlerts"
GOV_NOTIFY = "MappaGovAlerts"
CLOUDFLARE_MAP_URL = "https://connecticut-calculated-social-therefore.trycloudflare.com/map"
LOCATION_TTL_SECONDS = 300
MAX_CIV_PIN_RADIUS_M = 250.0
CLUSTER_RADIUS_M = 150.0

DEFAULT_CENTER = [26.45505, 87.27007]
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__)

# Latest GPS position reported by each tracked device: {device_id: {"lat": ..., "lon": ..., "updated_at": ...}}
locations = {}

# Map reports are kept in memory and reset when the server restarts.
reports = []
next_report_id = 1

GOV_KINDS = {"Fire", "Landslide", "Vaccination tent", "Other"}
CIVILIAN_KINDS = {"Fire", "Landslide", "Other"}

Emoji_kinds = {
    "Fire": "🔥",
    "Landslide": "⛰️",
    "Vaccination tent": "⛑️",
    "Other": "📍",
}

TRAPPED_KEYWORDS = (
    "trapped", "stuck", "inside", "help", "injured", "injury",
    "fase", "fasya", "fasayo", "basa", "ghair", "sahayata", "फसे", "फस्यो", "भित्र",
)
HIGH_SEV_KEYWORDS = (
    "explosion", "collapse", "major", "spread", "spreading", "hospital",
    "aago", "badhi", "flood", "आगो", "बाढी", "ठूलो",
)


def get_mode(raw: str | None = None) -> str:
    value = (raw if raw is not None else request.args.get("mode") or "gov").strip().lower()
    return "civilian" if value == "civilian" else "gov"


def prune_stale_locations() -> None:
    cutoff = time.time() - LOCATION_TTL_SECONDS
    stale_ids = [dev_id for dev_id, entry in locations.items() if entry.get("updated_at", 0) < cutoff]
    for dev_id in stale_ids:
        del locations[dev_id]


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius_m = 6_371_000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    return 2.0 * radius_m * math.asin(math.sqrt(min(1.0, max(0.0, a))))


def _post_ai_chat(messages: list[dict], temperature: float = 0.1) -> str:
    """Call the Gemini generateContent REST API and return its text response."""
    if not _has_gemini_key():
        raise RuntimeError(
            "GEMINI_API_KEY is missing. Set it in your environment and restart the app."
        )

    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent"
    )
    combined_prompt = "\\n\\n".join(
        m["content"] for m in messages if m.get("content")
    )
    payload = {
        "contents": [{"role": "user", "parts": [{"text": combined_prompt}]}],
        "generationConfig": {
            "temperature": temperature,
            "responseMimeType": "text/plain",
        },
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": GEMINI_API_KEY,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=AI_TIMEOUT_S) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1200]
        raise RuntimeError(f"Gemini API HTTP {exc.code}: {detail}") from exc
    except Exception as exc:
        raise RuntimeError(f"Could not reach Gemini API: {exc}") from exc

    candidates = body.get("candidates") or []
    if not candidates:
        feedback = body.get("promptFeedback") or {}
        raise RuntimeError(f"Gemini returned no response. Feedback: {feedback}")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text_parts = [str(part.get("text", "")) for part in parts if part.get("text")]
    if not text_parts:
        raise RuntimeError(f"Gemini returned no text: {body}")
    return "\\n".join(text_parts).strip()


def rule_based_triage(kind: str, description: str) -> dict:
    text = description.lower()
    trapped = any(k in text for k in TRAPPED_KEYWORDS)
    high_kw = any(k in text for k in HIGH_SEV_KEYWORDS)

    base_sev = {
        "Fire": 4,
        "Landslide": 4,
        "Other": 2,
        "Vaccination tent": 1,
    }.get(kind, 2)

    if trapped:
        severity = 5
    elif high_kw:
        severity = min(5, base_sev + 1)
    else:
        severity = base_sev

    resource = {
        "Fire": "Fire Brigade + Ambulance" if trapped else "Fire Brigade",
        "Landslide": "Rescue Team + Excavator",
        "Vaccination tent": "Medical Supply Unit",
        "Other": "Police Patrol / Assessment",
    }.get(kind, "Assessment")

    return {
        "category": kind,
        "severity": severity,
        "trapped": trapped,
        "confidence": 0.68 if (trapped or high_kw) else 0.55,
        "suggested_resource": resource,
        "source": "fallback",
    }


def _extract_json_object(raw_text: str) -> dict | None:
    raw_text = raw_text.strip()
    start = raw_text.find("{")
    end = raw_text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        parsed = json.loads(raw_text[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def triage_report(kind: str, description: str) -> dict:
    fallback = rule_based_triage(kind, description)
    if not _has_gemini_key():
        return fallback

    prompt = (
        "Classify this emergency report (English, Nepali, or Romanized Nepali). "
        "Return ONLY JSON with keys: category, severity (1-5 int), trapped (bool), "
        "confidence (0-1 float), suggested_resource.\n"
        f"Kind: {kind}\nDescription: {description[:400]}"
    )

    try:
        content = _post_ai_chat(
            [
                {"role": "system", "content": "Output valid JSON only."},
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
        )
        parsed = _extract_json_object(content)
        if not parsed:
            return fallback

        sev = max(1, min(5, int(parsed.get("severity", fallback["severity"]))))
        conf = max(0.0, min(1.0, float(parsed.get("confidence", 0.85))))
        trapped = bool(parsed.get("trapped", fallback["trapped"]))
        category = str(parsed.get("category") or kind).strip()
        if category not in GOV_KINDS:
            category = kind
        resource = str(parsed.get("suggested_resource") or fallback["suggested_resource"]).strip()[:80]

        return {
            "category": category,
            "severity": sev,
            "trapped": trapped,
            "confidence": round(conf, 2),
            "suggested_resource": resource,
            "source": "ai",
        }
    except Exception as exc:
        app.logger.warning("AI triage fallback: %s", exc)
        return fallback


def recompute_clusters() -> None:
    """Assign cluster_id and cluster_size for pins of the same kind within CLUSTER_RADIUS_M."""
    for r in reports:
        r["cluster_id"] = None
        r["cluster_size"] = 1

    cluster_num = 0
    visited = set()
    for i, base in enumerate(reports):
        if i in visited:
            continue
        cluster_num += 1
        members = [i]
        visited.add(i)
        for j in range(i + 1, len(reports)):
            if j in visited:
                continue
            other = reports[j]
            if other["kind"] == base["kind"]:
                dist = haversine_meters(base["lat"], base["lon"], other["lat"], other["lon"])
                if dist <= CLUSTER_RADIUS_M:
                    members.append(j)
                    visited.add(j)

        size = len(members)
        for idx in members:
            reports[idx]["cluster_id"] = cluster_num
            reports[idx]["cluster_size"] = size


def build_situation_brief() -> dict:
    if not reports:
        return {"brief": "कुनै सक्रिय रिपोर्ट छैन।", "source": "fallback", "clusters": 0}

    recompute_clusters()
    top = sorted(
        reports,
        key=lambda r: (
            1 if r.get("triage", {}).get("trapped") else 0,
            r.get("triage", {}).get("severity", 1),
            r.get("cluster_size", 1),
        ),
        reverse=True,
    )[:5]

    lines = []
    for r in top:
        t = r.get("triage", {})
        trap_note = " [TRAPPED]" if t.get("trapped") else ""
        lines.append(
            f"- {r['kind']} (S{t.get('severity', 1)}{trap_note}, x{r.get('cluster_size', 1)}): {r['description'][:90]}"
        )
    summary_input = "\n".join(lines)

    if _has_gemini_key():
        try:
            text = _post_ai_chat(
                [
                    {"role": "system", "content": "Be concise and operational."},
                    {
                        "role": "user",
                        "content": (
                            "Write a crisp 2-sentence emergency dispatch brief for responders "
                            "prioritizing trapped people and highest severity clusters:\n" + summary_input
                        ),
                    },
                ],
                temperature=0.2,
            ).strip()
            if text:
                return {
                    "brief": text[:360],
                    "source": "ai",
                    "clusters": len({r["cluster_id"] for r in reports}),
                }
        except Exception:
            pass

    lead = top[0]
    lead_t = lead.get("triage", {})
    brief = (
        f"Priority: {lead['kind']} (Severity {lead_t.get('severity', 1)}"
        f"{', TRAPPED flagged' if lead_t.get('trapped') else ''}) at ({lead['lat']:.4f}, {lead['lon']:.4f}) "
        f"with {lead.get('cluster_size', 1)} grouped report(s). "
        f"Dispatch: {lead_t.get('suggested_resource', 'Assessment')}."
    )
    return {
        "brief": brief,
        "source": "fallback",
        "clusters": len({r["cluster_id"] for r in reports}),
    }


def add_top_toolbar(m, center, zoom_start, title="Tracker", mode="gov"):
    map_var = m.get_name()
    lat, lon = center
    bar_h, bar_w, tab_w, radius = 40, 200, 28, 18
    is_civilian = mode == "civilian"
    mode_label = "Mappa.civ" if is_civilian else "Mappa.gov"

    vax_button = (
        ""
        if is_civilian
        else '<button type="button" class="report-choice" data-kind="Vaccination tent"><span class="emoji">⛑️</span>खोप शिविर</button>'
    )

    recent_panel = (
        ""
        if is_civilian
        else """
      <hr style="width:100%;border:0;border-top:1px solid #cbd5e1">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
        <strong>भर्खरका रिपोर्टहरू</strong>
        <button type="button" id="btn-brief" style="background:#0f172a;color:#fff;border:0;border-radius:5px;padding:3px 7px;font-size:11px;cursor:pointer">AI Brief</button>
      </div>
      <div id="ai-brief-box" style="display:none;background:#f1f5f9;border-left:3px solid #2563eb;border-radius:4px;padding:6px 8px;font-size:11px;line-height:1.35;color:#0f172a"></div>
      <div id="recent-feed"><span style="color:#64748b;font-size:12px">कुनै रिपोर्ट छैन।</span></div>
        """
    )

    html = f"""
    <style>
      html,body{{margin:0!important;padding:0!important;width:100%!important;height:100%!important;overflow:hidden!important}}
      #side-bar{{border-radius:0 0 {radius}px 0;overflow-y:auto;position:fixed!important;top:0!important;bottom:0!important;left:0!important;width:{bar_w}px!important;height:calc(100% - {bar_h}px)!important;z-index:2147483646!important;display:flex!important;flex-direction:column!important;align-items:stretch!important;gap:9px;padding:12px {tab_w+8}px 12px 12px;box-sizing:border-box;background:#fff;color:#0F172A;font-family:Arial,sans-serif;font-size:14px;transition:transform .25s ease!important}}
      #sidebar-grip{{position:absolute;top:50%;right:0;transform:translateY(-50%);width:{tab_w}px;height:76px;border:0;border-radius:0 6px 6px 0;background:transparent;cursor:pointer;display:flex;align-items:center;justify-content:center;gap:5px;padding:0}}
      #sidebar-grip span{{display:block;width:2px;height:45px;background:#0F172A;border-radius:2px;opacity:.75}}
      #top-bar{{border-radius:0 0 {radius}px 0;overflow:hidden;position:fixed!important;top:0!important;left:{bar_w}px!important;right:0!important;width:calc(100% - {bar_w}px)!important;height:{bar_h}px!important;z-index:2147483647!important;display:flex!important;align-items:center;gap:8px;padding:0 12px;box-sizing:border-box;background:#fff;color:#0F172A;font-family:Arial,sans-serif;font-size:14px;transition:left .25s ease,width .25s ease!important}}
      #top-bar button,.report-choice{{background:#2563EB;color:#fff;border:1px solid #3c4658;border-radius:6px;padding:7px 9px;cursor:pointer;text-align:left}}
      #top-bar button:hover{{background:#1d4ed8}}
      .report-choice{{background:#f1f5f9;color:#0f172a;border:1px solid #cbd5e1}}
      .report-choice.selected{{background:#dbeafe;border:2px solid #2563eb}}
      .report-choice .emoji{{font-size:19px;margin-right:8px}}
      #bar-status,#gps-status{{color:#475569;font-size:12px;word-break:break-word}}
      #selection-hint{{font-size:12px;color:#1d4ed8;min-height:30px}}
      #recent-feed{{display:flex;flex-direction:column;gap:6px;margin-top:2px}}
      .recent-item{{background:#f8fafc;border:1px solid #cbd5e1;border-radius:6px;padding:6px 8px;cursor:pointer;font-size:12px;line-height:1.35}}
      .recent-item:hover{{background:#eff6ff;border-color:#93c5fd}}
      .recent-item .meta{{display:flex;justify-content:space-between;align-items:center;gap:4px;font-weight:bold;color:#0f172a}}
      .badges{{display:flex;flex-wrap:wrap;gap:3px;margin-top:4px}}
      .badge{{font-size:10px;padding:1px 5px;border-radius:4px;font-weight:bold}}
      .sev-5,.sev-4{{background:#fee2e2;color:#991b1b}}
      .sev-3{{background:#fef3c7;color:#92400e}}
      .sev-2,.sev-1{{background:#e0f2fe;color:#075985}}
      .trap-badge{{background:#dc2626;color:#fff}}
      .src-badge{{background:#e2e8f0;color:#334155}}
      .cls-badge{{background:#ede9fe;color:#5b21b6}}
      .recent-item .desc{{color:#475569;margin-top:3px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}}
      #corner-curve{{position:fixed!important;top:{bar_h}px!important;left:{bar_w}px!important;width:{radius}px;height:{radius}px;z-index:2147483647!important;pointer-events:none;background:radial-gradient(circle at 100% 100%,transparent {radius}px,#fff {radius+.5}px);transition:left .25s ease!important}}
      .leaflet-top.leaflet-right{{top:{bar_h+10}px!important;right:10px!important;z-index:1000!important}}
      .leaflet-top.leaflet-left{{top:{bar_h+10}px!important;left:{bar_w+10}px!important;z-index:1000!important;transition:left .25s ease!important}}
      div.folium-map{{position:fixed!important;top:0!important;left:0!important;right:0!important;bottom:0!important;width:100%!important;height:100%!important;transition:left .25s ease,width .25s ease!important}}
      body.sidebar-closed #side-bar{{transform:translateX(calc(-100% + {tab_w}px))!important}}
      body.sidebar-closed #top-bar{{left:{tab_w}px!important;width:calc(100% - {tab_w}px)!important}}
      body.sidebar-closed #corner-curve{{left:{tab_w}px!important}}
      body.sidebar-closed .leaflet-top.leaflet-left{{left:{tab_w+10}px!important}}
      .report-emoji{{display:flex;align-items:center;justify-content:center;width:34px;height:34px;border-radius:50%;background:white;border:2px solid #334155;box-shadow:0 1px 5px #0006;font-size:21px}}
      .leaflet-marker-icon.mappa-civ-marker{{opacity:0.5!important}}
      .leaflet-marker-icon.mappa-gov-marker{{opacity:1!important}}
    </style>
    <aside id="side-bar">
      <strong>नक्सा रिपोर्टहरू</strong>
      <span id="bar-status">Loading reports...</span>
      <span id="gps-status">GPS: starting...</span>
      <div style="font-weight:bold;margin-top:5px">मार्कर छान्नुहोस्</div>
      <button type="button" class="report-choice" data-kind="Fire"><span class="emoji">🔥</span>आगो</button>
      <button type="button" class="report-choice" data-kind="Landslide"><span class="emoji">⛰️</span>पहिरो</button>
      {vax_button}
      <button type="button" class="report-choice" data-kind="Other"><span class="emoji">📍</span>अन्य</button>
      <div id="selection-hint">प्रकार छान्नुहोस्, त्यसपछि नक्सामा त्यसको ठाउँमा थिच्नुहोस्।</div>
      <hr style="width:100%;border:0;border-top:1px solid #cbd5e1">
      <strong>रिपोर्ट कसरी थप्ने?</strong>
      <span style="font-size:12px;line-height:1.5">1. मार्कर छान्नुहोस्<br>2. नक्साको कुनै बिन्दुमा थिच्नुहोस्।<br>3. विवरण लेख्नुहोस्।</span>
      {recent_panel}
      <button type="button" id="sidebar-grip" aria-label="Toggle sidebar"><span></span><span></span></button>
    </aside>
    <div id="top-bar"><strong>{mode_label}</strong><button type="button" id="btn-reset">Go back</button></div>
    <div id="corner-curve"></div>
    <script>
    window.addEventListener("load",()=>{{
      document.body.classList.toggle("mode-civilian",{str(is_civilian).lower()});
      const map=window["{map_var}"]; if(!map)return; map.invalidateSize();
      document.getElementById("btn-reset").addEventListener("click",()=>map.setView([{lat},{lon}],{zoom_start}));
      document.getElementById("sidebar-grip").addEventListener("click",()=>{{
        document.body.classList.toggle("sidebar-closed");setTimeout(()=>map.invalidateSize(),260);
      }});
    }});
    </script>
    """
    m.get_root().html.add_child(folium.Element(html))


def create_map(center, zoom_start=15, live_poll=False, mode="gov"):
    m = folium.Map(location=center, zoom_start=zoom_start, tiles=None,
                   control_scale=False, zoom_control=False)
    folium.TileLayer(
        tiles="https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        attr="Esri World Imagery", name="Satellite view",
        overlay=False, control=True
    ).add_to(m)
    folium.TileLayer(
        tiles="OpenStreetMap", attr="OpenStreetMap",
        name="Road View", overlay=False, control=True
    ).add_to(m)
    folium.LayerControl().add_to(m)
    m.get_root().html.add_child(folium.Element(
        "<style>.leaflet-control-attribution{display:none!important}</style>"
    ))

    if live_poll:
        add_top_toolbar(m, center=center, zoom_start=zoom_start, title="Mappa", mode=mode)
        map_var = m.get_name()
        js = f"""
        <script>
        (function(){{
          const mapName="{map_var}",MODE="{mode}",MAX_CIV_RADIUS_M={MAX_CIV_PIN_RADIUS_M};
          const deviceMarkers={{}},reportMarkers={{}};
          const icons={{"Fire":"🔥","Landslide":"⛰️","Vaccination tent":"⛑️","Other":"📍"}};
          let centeredOnce=false,selectedKind=null,ownCoords=null,civRadiusCircle=null;
          const getMap=()=>window[mapName];

          function haversineMeters(lat1,lon1,lat2,lon2){{
            const R=6371000,toRad=d=>d*Math.PI/180;
            const dLat=toRad(lat2-lat1),dLon=toRad(lon2-lon1);
            const a=Math.sin(dLat/2)**2+Math.cos(toRad(lat1))*Math.cos(toRad(lat2))*Math.sin(dLon/2)**2;
            return 2*R*Math.asin(Math.sqrt(Math.min(1,Math.max(0,a))));
          }}

          function getDeviceId(){{
            const key="mappa_device_id";
            let id=localStorage.getItem(key);
            if(!id){{
              id="dev_"+Math.random().toString(36).slice(2,8);
              localStorage.setItem(key,id);
            }}
            return id;
          }}

          function setGpsStatus(msg){{
            const el=document.getElementById("gps-status");
            if(el)el.textContent=msg;
          }}

          function updateCivRadiusCircle(){{
            const map=getMap();
            if(!map||MODE!=="civilian"||!ownCoords)return;
            const pt=[ownCoords.lat,ownCoords.lon];
            if(!civRadiusCircle){{
              civRadiusCircle=L.circle(pt,{{
                radius:MAX_CIV_RADIUS_M,
                color:"#60A5FA",
                fillColor:"#93C5FD",
                fillOpacity:0.04,
                weight:1.2,
                dashArray:"5,6"
              }}).addTo(map);
            }}else{{
              civRadiusCircle.setLatLng(pt);
            }}
          }}

          async function sendLocation(lat,lon){{
            ownCoords={{lat,lon}};
            updateCivRadiusCircle();
            const deviceId=getDeviceId();
            try{{
              const res=await fetch("/update",{{
                method:"POST",
                headers:{{"Content-Type":"application/json"}},
                body:JSON.stringify({{id:deviceId,lat,lon}})
              }});
              if(!res.ok)throw new Error("HTTP "+res.status);
              setGpsStatus("GPS: "+lat.toFixed(5)+", "+lon.toFixed(5));
            }}catch(e){{
              setGpsStatus("GPS upload failed: "+e.message);
            }}
          }}

          function startLocationSender(){{
            if(!navigator.geolocation){{
              setGpsStatus("GPS unavailable in this browser/WebView.");
              return;
            }}
            navigator.geolocation.watchPosition(
              pos=>sendLocation(pos.coords.latitude,pos.coords.longitude),
              err=>setGpsStatus("GPS error ("+err.code+"): "+err.message),
              {{enableHighAccuracy:true,maximumAge:3000,timeout:15000}}
            );
          }}

          function reportIcon(kind,reportMode){{
            const isCiv=reportMode==="civilian";
            return L.divIcon({{
              className:isCiv?"mappa-civ-marker":"mappa-gov-marker",
              html:'<div class="report-emoji">'+(icons[kind]||"📍")+'</div>',
              iconSize:[38,38],
              iconAnchor:[19,19]
            }});
          }}
          function popupNode(report){{
            const t=report.triage||{{}};
            const box=document.createElement("div");
            const title=document.createElement("strong");
            title.textContent=(report.kind||"Report")+" · S"+(t.severity||1);
            const desc=document.createElement("p");
            desc.textContent=report.description||"No description provided.";
            desc.style.margin="6px 0 0";
            const meta=document.createElement("div");
            meta.style.fontSize="11px";
            meta.style.color="#475569";
            meta.style.marginTop="4px";
            meta.textContent="Unit: "+(t.suggested_resource||"Assessment")+" · Cluster x"+(report.cluster_size||1);
            const aiButton=document.createElement("button");
            aiButton.type="button";
            aiButton.textContent="✨ AI overview";
            aiButton.style.cssText="margin-top:9px;padding:7px 10px;border:0;border-radius:7px;background:#0f172a;color:white;font-weight:600;cursor:pointer";
            const aiResult=document.createElement("div");
            aiResult.style.cssText="display:none;white-space:pre-wrap;margin-top:8px;padding:9px;background:#eff6ff;border-left:3px solid #2563eb;border-radius:6px;max-width:260px;font-size:12px;line-height:1.45;color:#0f172a";
            aiButton.addEventListener("click",async()=>{{
              aiButton.disabled=true;
              aiButton.textContent="分析 गर्दैछ... / Asking Gemini...";
              aiResult.style.display="block";
              aiResult.textContent="Gemini is reviewing this report...";
              try{{
                const res=await fetch("/reports/"+encodeURIComponent(report.id)+"/overview",{{method:"POST"}});
                const data=await res.json();
                if(!res.ok)throw new Error(data.error||("HTTP "+res.status));
                aiResult.textContent=data.overview||"Gemini returned an empty overview.";
                aiButton.textContent="↻ Refresh AI overview";
              }}catch(err){{
                aiResult.textContent="AI overview unavailable: "+err.message;
                aiButton.textContent="Try AI overview again";
              }}finally{{aiButton.disabled=false;}}
            }});
            box.append(title,desc,meta,aiButton,aiResult);
            return box;
          }}
          function showReport(report){{
            const isCiv=report.mode==="civilian";
            const targetOpacity=isCiv?0.5:1.0;

            if(reportMarkers[report.id]){{
              reportMarkers[report.id].setOpacity(targetOpacity);
              return;
            }}

            const marker=L.marker([report.lat,report.lon],{{
              icon:reportIcon(report.kind,report.mode),
              opacity:targetOpacity
            }}).addTo(getMap()).bindPopup(popupNode(report));

            marker.setOpacity(targetOpacity);
            reportMarkers[report.id]=marker;
          }}
          function renderRecentFeed(list){{
            const feed=document.getElementById("recent-feed");
            if(!feed)return;
            if(!list.length){{
              feed.innerHTML='<span style="color:#64748b;font-size:12px">कुनै रिपोर्ट छैन।</span>';
              return;
            }}
            const sorted=[...list].sort((a,b)=>{{
              const ta=a.triage||{{}},tb=b.triage||{{}};
              const trapDiff=(tb.trapped?1:0)-(ta.trapped?1:0);
              if(trapDiff!==0)return trapDiff;
              const sevDiff=(tb.severity||1)-(ta.severity||1);
              if(sevDiff!==0)return sevDiff;
              return (b.id||0)-(a.id||0);
            }});
            feed.innerHTML="";
            sorted.slice(0,6).forEach(r=>{{
              const t=r.triage||{{}};
              const sev=t.severity||1;
              const srcLabel=t.source==="ai"?("AI "+Math.round((t.confidence||0.8)*100)+"%"):"Rule";
              const item=document.createElement("div");
              item.className="recent-item";
              item.innerHTML=
                '<div class="meta"><span>'+(icons[r.kind]||"📍")+" "+r.kind+'</span><span>'+(r.created_at||"")+'</span></div>'+
                '<div class="badges">'+
                  '<span class="badge sev-'+sev+'">S'+sev+'</span>'+
                  (t.trapped?'<span class="badge trap-badge">TRAPPED</span>':'')+
                  ((r.cluster_size||1)>1?'<span class="badge cls-badge">x'+r.cluster_size+'</span>':'')+
                  '<span class="badge src-badge">'+srcLabel+'</span>'+
                '</div>';
              const d=document.createElement("div");
              d.className="desc";
              d.textContent=r.description||"";
              item.appendChild(d);
              item.addEventListener("click",()=>{{
                const map=getMap(),m=reportMarkers[r.id];
                if(map)map.setView([r.lat,r.lon],17);
                if(m)m.openPopup();
              }});
              feed.appendChild(item);
            }});
          }}
          async function loadReports(){{
            try{{
              const res=await fetch("/reports",{{cache:"no-store"}});if(!res.ok)return;
              const data=await res.json();data.forEach(showReport);
              renderRecentFeed(data);
              const status=document.getElementById("bar-status");
              if(status)status.textContent=data.length+" नक्सा रिपोर्टहरू";
            }}catch(e){{console.warn("Could not load reports",e);}}
          }}
          async function loadOwnLocation(){{
            if(window.__trackerPaused)return;
            const map=getMap();if(!map)return;
            try{{
              const deviceId=encodeURIComponent(getDeviceId());
              const res=await fetch("/locations?device_id="+deviceId,{{cache:"no-store"}});if(!res.ok)return;
              const data=await res.json(),ids=Object.keys(data);

              Object.keys(deviceMarkers).forEach(existingId=>{{
                if(!data[existingId]){{
                  map.removeLayer(deviceMarkers[existingId]);
                  delete deviceMarkers[existingId];
                }}
              }});

              ids.forEach(id=>{{
                const p=data[id],point=[p.lat,p.lon];
                ownCoords={{lat:p.lat,lon:p.lon}};
                updateCivRadiusCircle();
                if(!deviceMarkers[id]){{
                  deviceMarkers[id]=L.circleMarker(point,{{
                    radius:8,color:"#2563EB",fillColor:"#3B82F6",fillOpacity:.9,weight:2
                  }}).bindPopup("Your location").addTo(map);
                }}else deviceMarkers[id].setLatLng(point);
              }});

              if(!centeredOnce&&ids.length){{
                const params=new URLSearchParams(window.location.search);
                const qLat=parseFloat(params.get("lat")),qLon=parseFloat(params.get("lon"));
                if(Number.isFinite(qLat)&&Number.isFinite(qLon)){{
                  map.setView([qLat,qLon],16);
                }}else{{
                  const first=data[ids[0]];
                  map.setView([first.lat,first.lon],map.getZoom());
                }}
                centeredOnce=true;
              }}
            }}catch(e){{/* temporary network error */}}
          }}
          window.addEventListener("load",()=>{{
            const briefBtn=document.getElementById("btn-brief");
            if(briefBtn){{
              briefBtn.addEventListener("click",async()=>{{
                const box=document.getElementById("ai-brief-box");
                if(!box)return;
                box.style.display="block";
                box.textContent="Generating brief...";
                try{{
                  const res=await fetch("/brief",{{cache:"no-store"}});
                  const d=await res.json();
                  box.textContent="["+(d.source||"fallback").toUpperCase()+"] "+(d.brief||"");
                }}catch(e){{
                  box.textContent="Brief unavailable.";
                }}
              }});
            }}

            const params=new URLSearchParams(window.location.search);
            const qLat=parseFloat(params.get("lat")),qLon=parseFloat(params.get("lon"));
            if(Number.isFinite(qLat)&&Number.isFinite(qLon)){{
              getMap().setView([qLat,qLon],16);
              centeredOnce=true;
            }}

            document.querySelectorAll(".report-choice").forEach(button=>{{
              button.addEventListener("click",()=>{{
                selectedKind=button.dataset.kind;
                document.querySelectorAll(".report-choice").forEach(b=>b.classList.toggle("selected",b===button));
                document.getElementById("selection-hint").textContent=selectedKind+" selected — click its location on the map.";
              }});
            }});
            getMap().on("click",async event=>{{
              if(!selectedKind)return;
              const lat=event.latlng.lat,lon=event.latlng.lng;
              if(MODE==="civilian"){{
                if(!ownCoords){{
                  alert("Mappa.civ मा पिन राख्न GPS लोकेसन सक्रिय हुनुपर्छ।");
                  return;
                }}
                const distM=haversineMeters(ownCoords.lat,ownCoords.lon,lat,lon);
                if(distM>MAX_CIV_RADIUS_M){{
                  alert("Mappa.civ का पिनहरू तपाईंको GPS बाट "+MAX_CIV_RADIUS_M+" मिटर भित्र हुनुपर्छ (अहिले "+Math.round(distM)+" मिटर टाढा छ)।");
                  return;
                }}
              }}
              const description=window.prompt("Describe this "+selectedKind.toLowerCase()+" report:");
              if(description===null)return;
              if(!description.trim()){{alert("Please enter a description.");return;}}
              try{{
                const res=await fetch("/reports",{{method:"POST",headers:{{"Content-Type":"application/json"}},
                  body:JSON.stringify({{
                    kind:selectedKind,
                    mode:MODE,
                    device_id:getDeviceId(),
                    description:description.trim(),
                    lat,
                    lon
                  }})}});
                const report=await res.json();if(!res.ok)throw new Error(report.error||"Server error");
                showReport(report);
                loadReports();
                document.getElementById("selection-hint").textContent="रिपोर्ट थपियो। अर्को चिन्ह थप्न अर्को प्रकार छान्नुहोस्।";
              }}catch(e){{alert("Could not save report: "+e.message);}}
            }});
            startLocationSender();
            loadReports();loadOwnLocation();
            setInterval(loadReports,5000);setInterval(loadOwnLocation,3000);
          }});
        }})();
        </script>
        """
        m.get_root().html.add_child(folium.Element(js))
    return m


TRACKER_HTML = """
<!DOCTYPE html>
<html><head><meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body style="font-family:sans-serif;padding:20px">
  <h3>Device: {{ device_id }}</h3><p id="status">Requesting GPS permission...</p>
  <a href="/map" target="_blank">Open Live Map</a>
  <script>
    const deviceId = {{ device_id | tojson }};
    if (!navigator.geolocation) {
      document.getElementById("status").innerText = "This browser does not support geolocation.";
    } else {
      navigator.geolocation.watchPosition(pos => {
        const payload = {id: deviceId, lat: pos.coords.latitude, lon: pos.coords.longitude};
        document.getElementById("status").innerText =
          `Sending: ${payload.lat.toFixed(5)}, ${payload.lon.toFixed(5)}`;
        fetch("/update", {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify(payload)
        }).catch(() => {
          document.getElementById("status").innerText = "Could not contact the map server.";
        });
      }, err => {
        document.getElementById("status").innerText = "GPS Error: " + err.message;
      }, {enableHighAccuracy: true, maximumAge: 3000, timeout: 15000});
    }
  </script>
</body></html>
"""


@app.route("/track/<device_id>")
def track(device_id):
    return render_template_string(TRACKER_HTML, device_id=device_id)


@app.route("/update", methods=["POST"])
def update():
    prune_stale_locations()
    data = request.get_json(silent=True) or {}
    if not {"id", "lat", "lon"} <= data.keys():
        return jsonify(error="missing id, lat, or lon"), 400
    try:
        lat, lon = float(data["lat"]), float(data["lon"])
    except (TypeError, ValueError):
        return jsonify(error="latitude and longitude must be numbers"), 400
    if not math.isfinite(lat) or not math.isfinite(lon) or not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        return jsonify(error="invalid coordinates"), 400
    device_id = str(data["id"]).strip()
    if not device_id or len(device_id) > 64:
        return jsonify(error="invalid device id"), 400
    locations[device_id] = {"lat": lat, "lon": lon, "updated_at": time.time()}
    return jsonify(status="ok")


@app.route("/locations")
def get_locations():
    prune_stale_locations()
    device_id = (request.args.get("device_id") or "").strip()
    if not device_id or device_id not in locations:
        return jsonify({})
    entry = locations[device_id]
    return jsonify({device_id: {"lat": entry["lat"], "lon": entry["lon"]}})


def notify_ntfy(report: dict) -> None:
    mode = report.get("mode", "gov")
    topic = GOV_NOTIFY if mode == "civilian" else Notify
    emoji = Emoji_kinds.get(report["kind"], "📍")
    mode_tag = "Mappa.civ" if mode == "civilian" else "Mappa.gov"
    sev = report.get("triage", {}).get("severity", 1)
    url = f"{CLOUDFLARE_MAP_URL}?lat={report['lat']}&lon={report['lon']}&mode=gov"
    payload = {
        "topic": topic,
        "title": f"{emoji} {report['kind']} [S{sev} · {mode_tag}]",
        "message": report["description"][:200],
        "priority": 4 if sev >= 4 else 3,
        "click": url,
        "actions": [
            {
                "action": "view",
                "label": "Open Mappa.gov",
                "url": url,
                "clear": True,
            }
        ],
    }
    req = urllib.request.Request(
        "https://ntfy.sh",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=4)
    except Exception as exc:
        app.logger.warning("ntfy send failed: %s", exc)


@app.route("/ai-test")
def ai_test():
    """Verify that this server can authenticate and receive a Gemini response."""
    if not _has_gemini_key():
        return jsonify(ok=False, error="GEMINI_API_KEY is not configured"), 503
    try:
        answer = _post_ai_chat(
            [{"role": "user", "content": "Reply with exactly: Gemini connection OK"}],
            temperature=0,
        )
        return jsonify(ok=True, model=GEMINI_MODEL, response=answer)
    except Exception as exc:
        app.logger.exception("Gemini connection test failed")
        return jsonify(ok=False, model=GEMINI_MODEL, error=str(exc)), 502


@app.route("/brief")
def get_brief():
    return jsonify(build_situation_brief())


@app.route("/reports/<int:report_id>/overview", methods=["POST"])
def report_ai_overview(report_id: int):
    """Generate an on-demand Gemini assessment for one selected map report."""
    report = next((r for r in reports if r.get("id") == report_id), None)
    if report is None:
        return jsonify(error="Report not found. Refresh the map and try again."), 404
    if not _has_gemini_key():
        return jsonify(error="Gemini is not configured. Set GEMINI_API_KEY and restart Mappa."), 503

    triage = report.get("triage", {})
    prompt = (
        "You are an emergency-information assistant supporting trained human responders. "
        "Analyze only the information supplied; do not invent facts, victim counts, injuries, "
        "or confirmed hazards. Clearly label uncertainty and distinguish reported facts from "
        "your inferences. This is decision support, not a substitute for emergency services "
        "or dispatcher judgment. Keep the response concise and operational.\n\n"
        f"Incident type: {report.get('kind', 'Unknown')}\n"
        f"Description supplied by reporter: {report.get('description', '')}\n"
        f"Existing triage: severity S{triage.get('severity', 'unknown')}; "
        f"trapped flag: {triage.get('trapped', 'unknown')}; "
        f"suggested resource: {triage.get('suggested_resource', 'unknown')}\n"
        f"Nearby same-type cluster size: {report.get('cluster_size', 1)}\n"
        f"Report time: {report.get('created_at', 'unknown')}\n\n"
        "Return these headings: Situation overview; Potential risks; Recommended next steps; "
        "Information responders should verify. If the description is vague, say what is unknown. "
        "Do not claim that anyone is trapped or injured unless the report says so."
    )
    try:
        overview = _post_ai_chat(
            [{"role": "user", "content": prompt}],
            temperature=0.2,
        ).strip()
        if not overview:
            raise RuntimeError("Gemini returned an empty overview")
        report["ai_overview"] = overview[:5000]
        return jsonify(ok=True, model=GEMINI_MODEL, overview=report["ai_overview"])
    except Exception as exc:
        app.logger.exception("Per-report Gemini overview failed for report %s", report_id)
        return jsonify(ok=False, error=str(exc)), 502


@app.route("/reports", methods=["GET", "POST"])
def handle_reports():
    global next_report_id
    if request.method == "GET":
        recompute_clusters()
        return jsonify(reports)
    data = request.get_json(silent=True) or {}
    mode = get_mode(data.get("mode"))
    allowed_kinds = CIVILIAN_KINDS if mode == "civilian" else GOV_KINDS
    kind = str(data.get("kind", "")).strip()
    description = str(data.get("description", "")).strip()
    if kind not in allowed_kinds:
        return jsonify(error="invalid report type for this mode"), 400
    if not description:
        return jsonify(error="description is required"), 400
    try:
        lat, lon = float(data["lat"]), float(data["lon"])
    except (KeyError, TypeError, ValueError):
        return jsonify(error="valid coordinates are required"), 400
    if not math.isfinite(lat) or not math.isfinite(lon) or not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        return jsonify(error="invalid coordinates"), 400

    if mode == "civilian":
        prune_stale_locations()
        device_id = str(data.get("device_id") or request.headers.get("X-Device-Id") or "").strip()
        gps = locations.get(device_id)
        if not gps:
            return jsonify(error="active GPS location required within 250m to pin in Mappa.civ"), 403
        dist_m = haversine_meters(gps["lat"], gps["lon"], lat, lon)
        if dist_m > MAX_CIV_PIN_RADIUS_M:
            return jsonify(
                error=f"pin must be within {int(MAX_CIV_RADIUS_M)}m of your GPS ({dist_m:.0f}m away)"
            ), 403

    triage = triage_report(kind, description[:1000])
    report = {
        "id": next_report_id,
        "kind": kind,
        "mode": mode,
        "description": description[:1000],
        "lat": lat,
        "lon": lon,
        "created_at": time.strftime("%H:%M"),
        "triage": triage,
    }
    next_report_id += 1
    reports.append(report)
    recompute_clusters()
    notify_ntfy(report)
    return jsonify(report), 201


@app.route("/map")
def show_map():
    mode = get_mode()
    return create_map(center=DEFAULT_CENTER, zoom_start=15, live_poll=True, mode=mode).get_root().render()


@app.route("/gov")
def show_gov_map():
    return create_map(center=DEFAULT_CENTER, zoom_start=15, live_poll=True, mode="gov").get_root().render()


@app.route("/civ")
def show_civ_map():
    return create_map(center=DEFAULT_CENTER, zoom_start=15, live_poll=True, mode="civilian").get_root().render()


if __name__ == "__main__":
    html_path = os.path.join(BASE_DIR, "nepal_satellite_map.html")
    create_map(center=DEFAULT_CENTER, zoom_start=15, live_poll=False).save(html_path)
    print("नक्सा (Mappa.gov): http://127.0.0.1:5000/map")
    print("नक्सा (Mappa.civ): http://127.0.0.1:5000/map?mode=civilian")
    print("सर्टकटहरू: /gov र /civ")
    print("ट्र्याकरको उदाहरण: http://127.0.0.1:5000/track/phone1")
    print("निर्भरताहरू इन्स्टल गर्नुहोस्: pip install flask folium")
    print(f"Gemini model configured: {GEMINI_MODEL}")
    print("Gemini परीक्षण: http://127.0.0.1:5000/ai-test")
    webbrowser.open("http://127.0.0.1:5000/map")
    app.run(host="0.0.0.0", port=5000, debug=True)

