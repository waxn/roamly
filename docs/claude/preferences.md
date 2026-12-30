# User-facing preferences

_Read when: localStorage roamly_* preference keys._

## User-facing preferences

All stored in `localStorage` with `roamly_` prefix:

| Key | Values | Default |
|-----|--------|---------|
| `roamly_theme` | dark / light | dark |
| `roamly_speed_unit` | kmh / mph | kmh. Also picks the clock on Health: mph → 12-hour, kmh → 24-hour |
| `roamly_ach_filter` | Achievements category filter (`all` or a section's `data-cat`) | all |
| `roamly_ach_collapsed` | JSON array of minimised Achievements section keys | `[]` |
| `roamly_wrapped_seen` | Newest year whose Wrapped was opened here; hides the "New" marks and the banner | none |
| `roamly_wrapped_hidden` | Year whose Wrapped banner was closed here | none |
| `roamly_map_renderer` | vector / classic | vector |
| `roamly_speed_gradient` | on / off | on |
| `roamly_connect_lines` | on / off | off (Trip Lines mode on `/map/`: selective road-snapped lines + dwell blobs; a simpler accumulated-layer line overlay on `/editor/`) |
| `roamly_dwell_blobs` | on / off | on (Trip Lines mode only — draw stops as sized circles instead of a squiggly tangle) |
| `roamly_dwell_min_minutes` | 5 / 15 / 30 / 60 | 30 (minimum stay before it counts as a dwell blob) |
| `roamly_dwell_min_points` | 0 / 100 / 250 / 500 | 0 = off (independent point-count floor, alongside duration) |
| `roamly_dwell_radius_m` | 150 / 250 / 400 | 150 (how close points must be to count as the same stop) |
| `roamly_year_ago` | on / off | on (the header's "a year ago today" chip; Settings → General Preferences. `off` stops the page from even asking the server) |
| `roamly_year_ago_seen` | a `YYYY-MM-DD` | none (the year-ago date whose line last opened the chip's popover by itself; a different date opens it once more) |
| `roamly_show_heatmap` | on / off | on |
| `roamly_heatmap_intensity` | low / medium / high | medium |
| `roamly_dot_size` | small / medium / large | medium |
| `roamly_line_gap_minutes` | 5 / 10 / 20 / 60 | 20 |
| `roamly_detail_zoom` | 6 / 8 / 10 / 12 | 8 |
| `roamly_point_limit` | 2000–25000 | 5000 |
| `roamly_cluster_radius` | 30 / 50 / 80 | 50 |
| `roamly_default_time_range` | hours or 'all' | 24 |
| `roamly_globe` | on / off | off |
| `roamly_show_places` | on / off | off |
| `roamly_show_inferred` | on / off | on (filled-gap layer on the main map) |
| `roamly_transport_modes` | comma list of walk / cycle / vehicle / plane / boat / still / none | unset = every mode (map sidebar **transport** filter; `none` = unclassified; removed again once every mode is back on) |
| `roamly_map_sidebar` | JSON `{display, track, extra, panel, panel_narrow}` of booleans | unset = map display open, track + extra data closed, panel open (folded at ≤768px) — see map.md Sidebar layout |
| `roamly_load_more_pos` | corner / top | corner (where the map's "load all points" prompt sits: bottom-left as one tile with the total-vs-loaded count (which replaces the separate point-count tile while zoomed in), or top-centre under the notes pill; Settings → Appearance → Map layout) |
| `roamly_note_draft` | JSON `{date, text}` | unset (unsaved quick-note draft on the map; cleared on save) |
| `roamly_hide_suspect` | on / off | on ("hide outliers" — drops `flag='suspect'` points from the map) |
| `roamly_fog` | on / off | off |
| `roamly_map_tile_style` | Streets / Dark / Satellite / Mapbox Streets / Mapbox Outdoors / Mapbox Satellite | Streets |
| `roamly_snap_roads` | on / off | on (sidebar `snapped view` — display only, this browser; the account-wide master switch is `UserProfile.snap_to_roads`) |
| `roamly_intro_active` | '1' / unset | unset (whether the welcome tour is currently in progress — see `RoamlyIntro`) |
| `roamly_intro_step` | integer index | unset (which tour page to resume on the next page load) |
| `roamly_intro_spot` | integer index | unset (which spotlight on that page; `-1` = its last, used by Back) |
| `roamly_intro_from` (sessionStorage) | JSON `{x,y}` | unset (where the tour card last sat, so it flies in from there on the next page) |
| `roamly_cell_signal` | on / off | off (per-sample signal layer; follows the map's range picker) |
| `roamly_cell_coverage` | on / off | off (measured coverage squares per carrier; follows the range picker) |
| `roamly_cell_towers` | on / off | off (derived tower positions; **always all-time**, never date-filtered) |
| `roamly_hide_track` | on / off | off (hide the GPS layers so the cell layers read alone) |
| `roamly_editor_min_gap_s` | 5–900 (seconds) | 60 (map editor: recorded points further apart than this are a gap to fill) |
| `roamly_atlas_panel_w` | 360–720 (px) | 440 (Atlas layout: width of the map side panel; saved when you drag or key-resize its edge) |
| `roamly_hearth_collapsed` | 1 / 0 | 0 (Hearth layout: sidebar collapsed to the 64px icon rail) |
| `roamly_ch_map_hidden` | 1 / 0 | 0 (Chronicle layout, phone: the map strip above the feed is collapsed) |
| `roamly_ch_tm_dots` | on / off | off (Chronicle `/timeline/` and Journals maps, via the shared `day-map.js`: draw every recorded fix of the selected day as a dot, coloured by transport mode; sized by the classic `roamly_dot_size`) |
| `roamly_ch_tm_feedw` | px | unset (Chronicle `/timeline/`: width of the day feed, set by dragging the divider; double-click resets) |
| `roamly_ch_side` | 1 / 0 | 0 (Chronicle layout: sidebar collapsed to the 64px rail) |
| `roamly_ch_more` | 1 / 0 | 0 (Chronicle sidebar: the More group is open) |
| `roamly_ch_home_v1` | JSON `{v:2, order, hidden, lg, sm}` (`lg`/`sm` = `{tileId:{x,y,w,h}}` in grid cells; v1 `{order, hidden}` still reads) | default = auto layout (Chronicle Overview) |
| `roamly_ch_j_info` | 1 / 0 | auto (Chronicle Journals: entry column open) |
| `roamly_ch_pl_*` | JSON | Chronicle Places caches (detail, sort) |
| `roamly_ch_adv_*` | string | Chronicle Adventures: `_panel` (`1` = panel folded), `_pins` / `_members` (`on`/`off`, default on), `_dots` / `_heat` (`on`/`off`, default off: the route is drawn like the Timeline, a speed-coloured line, unless these are switched on; `_heat` replaced the shared `roamly_show_heatmap` here) |
| `roamly_trip_layout` | pinned / cols / tabs | pinned (trip blog page layout, beta: the corner toggle on the member and share pages; see trip-blog.md) |
| `roamly_ch_dt_cols` | JSON | Chronicle Raw data: resized column widths in px, `{"loc:<data-key>": w, "raw:<label>": w}`; double-clicking a header grip removes one |
| `roamly_ch_date` | YYYY-MM-DD (**sessionStorage**) | unset (Chronicle: the day last selected, so switching sections keeps it; `?d=` wins) |
