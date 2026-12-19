import os
import webbrowser
import math
import folium
from flask import Flask, jsonify, render_template_string, request

DEFAULT_CENTER = [26.45505, 87.27007]
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__)

# Latest GPS position reported by each tracked device.
locations = {}

# Map reports are kept in memory and reset when the server restarts.
reports = []
next_report_id = 1


def add_top_toolbar(m, center, zoom_start, title="Tracker"):
    map_var = m.get_name()
    lat, lon = center
    bar_h, bar_w, tab_w, radius = 40, 190, 28, 18

    html = f"""
    <style>
      html,body{{margin:0!important;padding:0!important;width:100%!important;height:100%!important;overflow:hidden!important}}
      #side-bar{{border-radius:0 0 {radius}px 0;overflow-y:auto;position:fixed!important;top:0!important;bottom:0!important;left:0!important;width:{bar_w}px!important;height:calc(100% - {bar_h}px)!important;z-index:2147483646!important;display:flex!important;flex-direction:column!important;align-items:stretch!important;gap:9px;padding:12px {tab_w+8}px 12px 12px;box-sizing:border-box;background:#fff;color:#0F172A;font-family:Arial,sans-serif;font-size:14px;transition:transform .25s ease!important}}
      #sidebar-grip{{position:absolute;top:50%;right:0;transform:translateY(-50%);width:{tab_w}px;height:76px;border:0;border-radius:0 6px 6px 0;background:transparent;cursor:pointer;display:flex;align-items:center;justify-content:center;gap:5px;padding:0}}
      #sidebar-grip span{{display:block;width:2px;height:45px;background:#0F172A;border-radius:2px;opacity:.75}}
      #top-bar{{border-radius:0 0 {radius}px 0;overflow:hidden;position:fixed!important;top:0!important;left:{bar_w}px!important;right:0!important;width:calc(100% - {bar_w}px)!important;height:{bar_h}px!important;z-index:2147483647!important;display:flex!important;align-items:center!important;gap:8px;padding:0 12px;box-sizing:border-box;background:#fff;color:#0F172A;font-family:Arial,sans-serif;font-size:14px;transition:left .25s ease,width .25s ease!important}}
      #top-bar button,.report-choice{{background:#2563EB;color:#fff;border:1px solid #3c4658;border-radius:6px;padding:7px 9px;cursor:pointer;text-align:left}}
      #top-bar button:hover{{background:#1d4ed8}}
      .report-choice{{background:#f1f5f9;color:#0f172a;border:1px solid #cbd5e1}}
      .report-choice.selected{{background:#dbeafe;border:2px solid #2563eb}}
      .report-choice .emoji{{font-size:19px;margin-right:8px}}
      #bar-status{{color:#475569;font-size:12px}}
      #selection-hint{{font-size:12px;color:#1d4ed8;min-height:30px}}
      #corner-curve{{position:fixed!important;top:{bar_h}px!important;left:{bar_w}px!important;width:{radius}px;height:{radius}px;z-index:2147483647!important;pointer-events:none;background:radial-gradient(circle at 100% 100%,transparent {radius}px,#fff {radius+.5}px);transition:left .25s ease!important}}
      .leaflet-top.leaflet-right{{top:{bar_h+10}px!important;right:10px!important;z-index:1000!important}}
      .leaflet-top.leaflet-left{{top:{bar_h+10}px!important;left:{bar_w+10}px!important;z-index:1000!important;transition:left .25s ease!important}}
      div.folium-map{{position:fixed!important;top:0!important;left:0!important;right:0!important;bottom:0!important;width:100%!important;height:100%!important;transition:left .25s ease,width .25s ease!important}}
      body.sidebar-closed #side-bar{{transform:translateX(calc(-100% + {tab_w}px))!important}}
      body.sidebar-closed #top-bar{{left:{tab_w}px!important;width:calc(100% - {tab_w}px)!important}}
      body.sidebar-closed #corner-curve{{left:{tab_w}px!important}}
      body.sidebar-closed .leaflet-top.leaflet-left{{left:{tab_w+10}px!important}}
      .report-emoji{{display:flex;align-items:center;justify-content:center;width:34px;height:34px;border-radius:50%;background:white;border:2px solid #334155;box-shadow:0 1px 5px #0006;font-size:21px}}
    </style>
    <aside id="side-bar">
      <strong>Map reports</strong>
      <span id="bar-status">Loading reports...</span>
      <div style="font-weight:bold;margin-top:5px">Choose a marker</div>
      <button type="button" class="report-choice" data-kind="Fire"><span class="emoji">🔥</span>Fire</button>
      <button type="button" class="report-choice" data-kind="Landslide"><span class="emoji">⛰️</span>Landslide</button>
      <button type="button" class="report-choice" data-kind="Vaccination tent"><span class="emoji">⛑️</span>Vaccination tent</button>
      <button type="button" class="report-choice" data-kind="Other"><span class="emoji">📍</span>Other</button>
      <div id="selection-hint">Choose a type, then click its location on the map.</div>
      <hr style="width:100%;border:0;border-top:1px solid #cbd5e1">
      <strong>How to add a report</strong>
      <span style="font-size:12px;line-height:1.5">1. Choose a marker<br>2. Click a point on the map.<br>3. Enter a description.</span>
      <button type="button" id="sidebar-grip" aria-label="Toggle sidebar"><span></span><span></span></button>
    </aside>
    <div id="top-bar"><strong>{title}</strong><button type="button" id="btn-reset">Go back</button></div>
    <div id="corner-curve"></div>
    <script>
    window.addEventListener("load",()=>{{
      const map=window["{map_var}"]; if(!map)return; map.invalidateSize();
      document.getElementById("btn-reset").addEventListener("click",()=>map.setView([{lat},{lon}],{zoom_start}));
      document.getElementById("sidebar-grip").addEventListener("click",()=>{{
        document.body.classList.toggle("sidebar-closed");setTimeout(()=>map.invalidateSize(),260);
      }});
    }});
    </script>
    """
    m.get_root().html.add_child(folium.Element(html))


def create_map(center, zoom_start=15, live_poll=False):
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
        add_top_toolbar(m, center=center, zoom_start=zoom_start, title="Mappa")
        map_var = m.get_name()
        js = f"""
        <script>
        (function(){{
          const mapName="{map_var}",deviceMarkers={{}},reportMarkers={{}};
          const palette=["blue","red","green","purple"];
          const icons={{"Fire":"🔥","Landslide":"⛰️","Vaccination tent":"⛑️","Other":"📍"}};
          let centeredOnce=false,selectedKind=null;
          const getMap=()=>window[mapName];

          function reportIcon(kind){{
            return L.divIcon({{className:"",html:'<div class="report-emoji">'+(icons[kind]||"📍")+'</div>',iconSize:[38,38],iconAnchor:[19,19]}});
          }}
          function popupNode(report){{
            const box=document.createElement("div"),title=document.createElement("strong"),desc=document.createElement("p");
            title.textContent=(report.kind||"Report")+" report";
            desc.textContent=report.description||"No description provided.";
            desc.style.margin="6px 0 0";box.append(title,desc);return box;
          }}
          function showReport(report){{
            if(reportMarkers[report.id])return;
            reportMarkers[report.id]=L.marker([report.lat,report.lon],{{icon:reportIcon(report.kind)}})
              .addTo(getMap()).bindPopup(popupNode(report));
          }}
          async function loadReports(){{
            try{{
              const res=await fetch("/reports",{{cache:"no-store"}});if(!res.ok)return;
              const data=await res.json();data.forEach(showReport);
              const status=document.getElementById("bar-status");
              if(status)status.textContent=data.length+" map report"+(data.length===1?"":"s");
            }}catch(e){{console.warn("Could not load reports",e);}}
          }}
          async function loadDeviceLocations(){{
            if(window.__trackerPaused)return;
            const map=getMap();if(!map)return;
            try{{
              const res=await fetch("/locations",{{cache:"no-store"}});if(!res.ok)return;
              const data=await res.json(),ids=Object.keys(data);
              ids.forEach((id,index)=>{{
                const p=data[id],point=[p.lat,p.lon];
                if(!deviceMarkers[id]){{
                  const color=palette[index%palette.length];
                  deviceMarkers[id]=L.circleMarker(point,{{radius:8,color,fillColor:color,fillOpacity:.85,weight:2}})
                    .bindPopup("Device: "+id).addTo(map);
                }}else deviceMarkers[id].setLatLng(point);
              }});
              if(!centeredOnce&&ids.length){{
                const first=data[ids[0]];map.setView([first.lat,first.lon],map.getZoom());centeredOnce=true;
              }}
            }}catch(e){{/* temporary network error */}}
          }}
          window.addEventListener("load",()=>{{
            document.querySelectorAll(".report-choice").forEach(button=>{{
              button.addEventListener("click",()=>{{
                selectedKind=button.dataset.kind;
                document.querySelectorAll(".report-choice").forEach(b=>b.classList.toggle("selected",b===button));
                document.getElementById("selection-hint").textContent=selectedKind+" selected — click its location on the map.";
              }});
            }});
            getMap().on("click",async event=>{{
              if(!selectedKind)return;
              const description=window.prompt("Describe this "+selectedKind.toLowerCase()+" report:");
              if(description===null)return;
              if(!description.trim()){{alert("Please enter a description.");return;}}
              try{{
                const res=await fetch("/reports",{{method:"POST",headers:{{"Content-Type":"application/json"}},
                  body:JSON.stringify({{kind:selectedKind,description:description.trim(),lat:event.latlng.lat,lon:event.latlng.lng}})}});
                const report=await res.json();if(!res.ok)throw new Error(report.error||"Server error");
                showReport(report);
                document.getElementById("selection-hint").textContent="Report added. Choose another type to add another marker.";
              }}catch(e){{alert("Could not save report: "+e.message);}}
            }});
            loadReports();loadDeviceLocations();
            setInterval(loadReports,5000);setInterval(loadDeviceLocations,3000);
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
    data = request.get_json(silent=True) or {}
    if not {"id", "lat", "lon"} <= data.keys():
        return jsonify(error="missing id, lat, or lon"), 400
    try:
        lat, lon = float(data["lat"]), float(data["lon"])
    except (TypeError, ValueError):
        return jsonify(error="latitude and longitude must be numbers"), 400
    if not math.isfinite(lat) or not math.isfinite(lon) or not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        return jsonify(error="invalid coordinates"), 400
    locations[str(data["id"])] = {"lat": lat, "lon": lon}
    return jsonify(status="ok")


@app.route("/locations")
def get_locations():
    return jsonify(locations)


@app.route("/reports", methods=["GET", "POST"])
def handle_reports():
    global next_report_id
    if request.method == "GET":
        return jsonify(reports)
    data = request.get_json(silent=True) or {}
    kind = str(data.get("kind", "")).strip()
    description = str(data.get("description", "")).strip()
    if kind not in {"Fire", "Landslide", "Vaccination tent", "Other"}:
        return jsonify(error="invalid report type"), 400
    if not description:
        return jsonify(error="description is required"), 400
    try:
        lat, lon = float(data["lat"]), float(data["lon"])
    except (KeyError, TypeError, ValueError):
        return jsonify(error="valid coordinates are required"), 400
    if not math.isfinite(lat) or not math.isfinite(lon) or not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        return jsonify(error="invalid coordinates"), 400
    report = {"id": next_report_id, "kind": kind, "description": description[:1000], "lat": lat, "lon": lon}
    next_report_id += 1
    reports.append(report)
    return jsonify(report), 201


@app.route("/map")
def show_map():
    center = DEFAULT_CENTER
    if locations:
        first = next(iter(locations.values()))
        center = [first["lat"], first["lon"]]
    return create_map(center=center, zoom_start=15, live_poll=True).get_root().render()


if __name__ == "__main__":
    html_path = os.path.join(BASE_DIR, "nepal_satellite_map.html")
    create_map(center=DEFAULT_CENTER, zoom_start=15, live_poll=False).save(html_path)
    print("Map: http://127.0.0.1:5000/map")
    print("Tracker example: http://127.0.0.1:5000/track/phone1")
    print("Install dependencies: pip install flask folium")
    webbrowser.open("http://127.0.0.1:5000/map")
    app.run(host="0.0.0.0", port=5000, debug=True)
