Mappa: Live GPS Tracker & Emergency Map

A lightweight Flask + Folium web app for tracking devices in real time, viewing Esri World Imagery / OpenStreetMap layers, and reporting quick map markers (such as fire, landslide, vaccination tent, or other incidents).
- map.py: Flask server, Folium map builder, toolbar/sidebar HTML/CSS/JS, and tracking template.

Requirements

. Python 3.9+
. flask
. folium

Install dependencies:

bash:
pip install flask folium

And Run:
cloudflared tunnel --url http://localhost:5000 (to get your url for webview)