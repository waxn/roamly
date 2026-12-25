package com.roamly.data.api

import com.google.gson.annotations.SerializedName

// --- Location ---

data class LocationPoint(
    val id: Int = 0,
    val lat: Double,
    val lng: Double,
    val timestamp: String,
    val altitude: Double? = null,
    val accuracy: Double? = null,
    val speed: Double? = null,
    val battery: Double? = null,
    val city: String? = null,
    val state: String? = null,
    val country: String? = null,
    @SerializedName("country_code") val countryCode: String? = null,
    /** Which device recorded this point. The API nests locations under their
     *  device rather than repeating it per point, so this is filled in by the
     *  caller (LocationStore / MapViewModel), never by Gson. */
    val deviceId: String? = null,
    /** 'suspect' when the quality scan flagged the fix (map "hide outliers"). */
    val flag: String? = null,
    /** walk / cycle / vehicle / plane / boat / still, or blank before detection ran. */
    @SerializedName("transport_mode") val transportMode: String? = null,
)

data class DeviceLocations(
    @SerializedName("device_id") val deviceId: String,
    val name: String,
    val locations: List<LocationPoint>,
)

data class DeviceInfo(
    val id: Int = 0,
    @SerializedName("device_id") val deviceId: String,
    val name: String? = null,
)

data class DevicesResponse(val devices: List<DeviceInfo> = emptyList())

data class LocationsResponse(
    val devices: List<DeviceLocations>,
    // Cursor-pagination metadata — used by the incremental sync to page through
    // the full history in ascending order (see LocationStore.sync()).
    @SerializedName("has_more")          val hasMore: Boolean = false,
    @SerializedName("next_before_value") val nextBeforeValue: String? = null,
    @SerializedName("next_before_id")    val nextBeforeId: Int? = null,
    /** Echoed back; an older server answers "timestamp" to `sort_key=id`. */
    @SerializedName("sort_key") val sortKey: String? = null,
)

// Flat, one-row-per-point shape backing the raw Location Data table (mirrors the
// web /data/ page). The same /api/locations/ payload also carries a grouped
// `devices` list for map sync — that's LocationsResponse; this reads the flat
// `locations` array instead.
data class LocationTableRow(
    val id: Int,
    val device: String = "",
    val lat: Double? = null,
    val lng: Double? = null,
    val city: String? = null,
    val state: String? = null,
    val country: String? = null,
    @SerializedName("country_code") val countryCode: String? = null,
    @SerializedName("place_name")   val placeName: String? = null,
    @SerializedName("poi_name")     val poiName: String? = null,
    @SerializedName("custom_place") val customPlace: String? = null,
    val altitude: Double? = null,
    val accuracy: Double? = null,
    val speed: Double? = null,
    val battery: Double? = null,
    val timestamp: String = "",
    val flag: String? = null,
)

data class LocationTableResponse(
    val locations: List<LocationTableRow> = emptyList(),
    @SerializedName("sort_key") val sortKey: String = "timestamp",
    @SerializedName("sort_dir") val sortDir: String = "desc",
    @SerializedName("has_more") val hasMore: Boolean = false,
    @SerializedName("next_before_value") val nextBeforeValue: String? = null,
    @SerializedName("next_before_id")    val nextBeforeId: Int? = null,
)

// Raw data sources. Nullable on purpose: Gson skips Kotlin defaults on response models.
data class RawSourceInfo(val key: String? = null, val label: String? = null, val device: Boolean? = null, val range: Boolean? = null)
data class RawSourcesResponse(val sources: List<RawSourceInfo>? = null)
data class RawColumn(val key: String? = null, val label: String? = null, val type: String? = null)
data class RawSourceResponse(
    val columns: List<RawColumn>? = null,
    val rows: List<Map<String, Any?>>? = null,
    @SerializedName("has_more") val hasMore: Boolean? = null,
    @SerializedName("next_before_value") val nextBeforeValue: String? = null,
    @SerializedName("next_before_id") val nextBeforeId: Double? = null,
)

data class TrackPoint(
    @SerializedName("c") val coordinates: List<Double>,
    val ts: Long? = null,
    val city: String? = null,
    val state: String? = null,
    val country: String? = null,
)

data class TrackDevice(
    val id: String,
    val name: String,
    val total: Int = 0,
    val hidden: Int = 0,
    val points: List<TrackPoint> = emptyList(),
)

data class TrackResponse(
    val devices: List<TrackDevice> = emptyList(),
)

// --- Stats ---

data class StatsResponse(
    @SerializedName("total_points")   val totalPoints: Int = 0,
    val countries: Int = 0,
    val cities: Int = 0,
    val states: Int = 0,
    val devices: Int = 0,
    @SerializedName("first_location") val firstLocation: String? = null,
    @SerializedName("last_location")  val lastLocation: String? = null,
)

// Distance + transport (nullable: Gson skips Kotlin defaults on response models).
data class DistanceResponse(
    val days: List<String>? = null,
    val distances: List<Double>? = null,
    @SerializedName("total_km") val totalKm: Double? = null,
)

data class DistanceUnitResponse(@SerializedName("distance_unit") val distanceUnit: String? = null)

data class TransportMode(val mode: String? = null, val km: Double? = null, val points: Int? = null, val hours: Double? = null)
data class TransportResponse(val modes: List<TransportMode>? = null, val unclassified: Int? = null)

// --- Yearly Overview ---

data class PeriodStats(
    val points: Int = 0,
    val countries: Int = 0,
    val cities: Int = 0,
)

data class MonthlyBucket(
    val month: Int = 0,
    val points: Int = 0,
)

data class TopCity(
    val city: String,
    val country: String? = null,
    val count: Int = 0,
)

data class TopCountry(
    val country: String,
    val count: Int = 0,
)

data class YearlyOverviewResponse(
    val year: Int = 0,
    @SerializedName("this_week")  val thisWeek: PeriodStats = PeriodStats(),
    @SerializedName("last_week")  val lastWeek: PeriodStats = PeriodStats(),
    @SerializedName("this_month") val thisMonth: PeriodStats = PeriodStats(),
    @SerializedName("last_month") val lastMonth: PeriodStats = PeriodStats(),
    @SerializedName("this_year")  val thisYear: PeriodStats = PeriodStats(),
    @SerializedName("last_year")  val lastYear: PeriodStats = PeriodStats(),
    @SerializedName("monthly_breakdown") val monthlyBreakdown: List<MonthlyBucket> = emptyList(),
    @SerializedName("top_cities")    val topCities: List<TopCity> = emptyList(),
    @SerializedName("top_countries") val topCountries: List<TopCountry> = emptyList(),
)

// --- Visits ---

data class CountryVisit(
    val country: String,
    @SerializedName("country_code")   val countryCode: String? = null,
    @SerializedName("location_count") val locationCount: Int = 0,
    @SerializedName("city_count")     val cityCount: Int = 0,
)

data class CityVisit(
    val city: String,
    val state: String? = null,
    val country: String? = null,
    @SerializedName("visit_count") val visitCount: Int = 0,
)

data class VisitsResponse(
    val countries: List<CountryVisit>,
    val cities: List<CityVisit>,
)

// --- Trips ---

data class TripLatLng(
    val lat: Double,
    val lng: Double,
    val timestamp: String? = null,
    val speed: Double? = null,
    val city: String? = null,
    val country: String? = null,
)

data class TripResponse(
    val id: Int,
    val name: String,
    val description: String? = null,
    val subtitle: String? = null,
    val device: String? = null,
    @SerializedName("start_time")     val startTime: String,
    @SerializedName("end_time")       val endTime: String,
    // The list endpoint sends location_count/member_count; the detail endpoint
    // instead sends total_location_count + the full locations[] and members[].
    @SerializedName("location_count") val locationCount: Int = 0,
    @SerializedName("member_count")   val memberCount: Int = 0,
    @SerializedName("total_location_count") val totalLocationCount: Int = 0,
    // Nullable on purpose: only the detail endpoint sends it, and Gson skips
    // Kotlin defaults on this class (no no-arg constructor), so a list-endpoint
    // trip gets null here despite any `= emptyList()`.
    val locations: List<TripLatLng>? = null,
    val members: List<PalMember>? = null,
    @SerializedName("is_public")      val isPublic: Boolean = false,
    @SerializedName("is_creator")     val isCreator: Boolean = false,
    @SerializedName("public_slug")    val publicSlug: String? = null,
    // Detail-endpoint rich content (empty on the list endpoint).
    @SerializedName("cover_image")     val coverImage: String? = null,
    @SerializedName("cover_thumbnail") val coverThumbnail: String? = null,
    /** List endpoint only: ~60 [lat, lng] pairs of the route, for the card preview. */
    val preview: List<List<Double>>? = null,
    val body: List<BodyBlock> = emptyList(),
    val places: List<PlacePayload> = emptyList(),
    @SerializedName("planned_stops")   val plannedStops: List<PlannedStop> = emptyList(),
    @SerializedName("day_notes")       val dayNotes: List<DayNote> = emptyList(),
    val categories: List<TripCategory> = emptyList(),
    // photo id (as a string key) -> media. photo_grid blocks reference these ids.
    val photos: Map<String, MediaItem> = emptyMap(),
    @SerializedName("invite_token")    val inviteToken: String? = null,
    @SerializedName("invite_url")      val inviteUrl: String? = null,
    // username -> that member's own device track for the trip window.
    @SerializedName("member_locations") val memberLocations: Map<String, List<TripLatLng>> = emptyMap(),
) {
    /** Best available point count regardless of which endpoint produced this. */
    val pointCount: Int get() = if (totalLocationCount > 0) totalLocationCount else maxOf(locationCount, locations?.size ?: 0)
    /** Best available member count regardless of endpoint. */
    val memberCountResolved: Int get() = members?.size ?: memberCount
}

// A single Story block. `content` is read loosely as raw JSON and its fields are
// pulled out per block.type at render time (mirrors the web's untyped renderer);
// the document format still evolves web-side, so avoid a rigid typed union here.
data class BodyBlock(
    val type: String = "",
    val content: com.google.gson.JsonObject? = null,
)

data class PlacePayload(
    val id: Int,
    val name: String = "",
    val latitude: Double? = null,
    val longitude: Double? = null,
    val notes: String? = null,
    val rating: Int? = null,
    val category: String? = null,
)

data class MediaItem(
    val id: Int = 0,
    val type: String = "image",   // "image" | "video"
    val url: String? = null,
    val video: String? = null,
    val thumb: String? = null,
)

data class PlannedStop(
    val id: Int,
    val name: String = "",
    val latitude: Double? = null,
    val longitude: Double? = null,
    @SerializedName("location_name") val locationName: String? = null,
    @SerializedName("arrival_date")  val arrivalDate: String? = null,
    val nights: Int? = null,
    val transport: String? = null,
    val notes: String? = null,
    val accommodation: String? = null,
    val order: Int = 0,
)

data class DayNotePlace(
    val id: Int,
    val name: String = "",
    val rating: Int? = null,
    val category: String? = null,
    val latitude: Double? = null,
    val longitude: Double? = null,
)

data class DayNote(
    val id: Int,
    val date: String = "",
    @SerializedName("author_id") val authorId: Int? = null,
    val author: String = "",
    val avatar: String? = null,
    val title: String = "",
    val body: String = "",
    @SerializedName("place_id") val placeId: Int? = null,
    val place: DayNotePlace? = null,
    @SerializedName("is_mine")   val isMine: Boolean = false,
    val photos: List<MediaItem> = emptyList(),
    @SerializedName("updated_at") val updatedAt: String? = null,
)

data class TripCategory(val slug: String = "", val label: String = "")

// --- Day Log write ---

data class DayNoteResponse(
    val status: String = "",
    @SerializedName("day_note") val dayNote: DayNote? = null,
)

data class SaveDayNoteRequest(
    val title: String,
    val body: String,
    @SerializedName("place_id") val placeId: Int? = null,
)

// --- Itinerary (PlannedStop) write ---
// All fields nullable so a reorder can send only `order` (Gson omits nulls, and
// the server only touches keys present in the request).

data class PlannedStopRequest(
    val name: String? = null,
    @SerializedName("location_name") val locationName: String? = null,
    val latitude: Double? = null,
    val longitude: Double? = null,
    @SerializedName("arrival_date") val arrivalDate: String? = null,
    val nights: Int? = null,
    val transport: String? = null,
    val notes: String? = null,
    val accommodation: String? = null,
    val order: Int? = null,
)

data class PlannedStopResponse(
    val status: String = "",
    val stop: PlannedStop? = null,
)

// --- Blurb create + invites ---

data class CreateBlurbResponse(
    val status: String = "",
    @SerializedName("blurb_id") val blurbId: Int? = null,
    @SerializedName("photo_ids") val photoIds: List<Int> = emptyList(),
)

data class InviteRequest(val rotate: Boolean = false)

data class InviteResponse(
    val status: String = "",
    @SerializedName("invite_token") val inviteToken: String? = null,
    @SerializedName("invite_url") val inviteUrl: String? = null,
)

data class TripsListResponse(val trips: List<TripResponse>)

data class CreateTripRequest(
    val name: String,
    val description: String? = null,
    @SerializedName("device_id") val deviceId: String = "",
    @SerializedName("start_time") val startTime: String = "",
    @SerializedName("end_time") val endTime: String = "",
)

// --- Trip members ---

data class PalMember(
    @SerializedName("user_id")  val userId: Int,
    val username: String,
    val role: String,
    @SerializedName("joined_at") val joinedAt: String? = null,
    @SerializedName("can_remove") val canRemove: Boolean = false,
)

// --- Timeline ---

data class TimelineEvent(
    val type: String,      // "blurb" or "milestone"
    val id: Int,
    val author: String? = null,
    @SerializedName("author_id") val authorId: Int? = null,
    val text: String? = null,
    val title: String? = null,
    val description: String? = null,
    val emoji: String? = null,
    val latitude: Double? = null,
    val longitude: Double? = null,
    @SerializedName("location_name") val locationName: String? = null,
    @SerializedName("created_at")    val createdAt: String? = null,
    val date: String? = null,
    val rating: Int? = null,
    val category: String? = null,
    val photos: List<MediaItem> = emptyList(),
    @SerializedName("can_delete")    val canDelete: Boolean = false,
    @SerializedName("comment_count") val commentCount: Int = 0,
)

data class TimelineResponse(
    val events: List<TimelineEvent>,
    val page: Int = 1,
    @SerializedName("has_more") val hasMore: Boolean = false,
)

// --- Comments ---

data class Comment(
    val id: Int,
    val author: String,
    @SerializedName("author_id") val authorId: Int? = null,
    val text: String,
    @SerializedName("created_at") val createdAt: String,
    @SerializedName("can_delete") val canDelete: Boolean = false,
)

data class CommentsResponse(val comments: List<Comment>)

data class CreateCommentResponse(
    val status: String,
    val comment: Comment? = null,
    @SerializedName("comment_id") val commentId: Int? = null,
)

// --- Request bodies (JSON) ---

data class CreateCommentRequest(val text: String)

data class AddMemberRequest(val username: String)

data class CreateMilestoneRequest(
    val title: String,
    val description: String = "",
    val emoji: String = "🏁",
    val date: String,
)

// --- Auth / API key ---

data class ApiKeyResponse(
    val status: String,
    val key: String,
    val name: String,
    val id: Int,
)

// Optional Mapbox public token, configured on the web and read here so the
// map can use the same Mapbox basemap the user picked on their other devices.
data class MapboxTokenResponse(
    @SerializedName("mapbox_token") val mapboxToken: String? = null,
)

// --- AI "Ask" ---

// Whether the requesting user has AI Ask enabled/configured on the server —
// used to decide whether to show the Ask tab at all.
data class AiConfigResponse(
    @SerializedName("ai_ask_enabled") val aiAskEnabled: Boolean = false,
    @SerializedName("configured")     val configured: Boolean = false,
)

data class AskMessage(
    val role: String,
    val content: String,
)

data class AskRequest(
    val messages: List<AskMessage>,
    @SerializedName("tz_offset") val tzOffset: Int = 0,
)

data class AskResponse(
    val reply: String? = null,
    val error: String? = null,
    /** A journal tool was refused because journals are locked on this phone. */
    @SerializedName("journal_locked") val journalLocked: Boolean = false,
)

// --- Journal lock ---

data class JournalLockState(
    val enabled: Boolean = false,
    val unlocked: Boolean = true,
    @SerializedName("has_pin") val hasPin: Boolean = false,
    val devices: List<JournalLockDeviceDto> = emptyList(),
    @SerializedName("pin_locked_out") val pinLockedOut: Boolean = false,
    @SerializedName("email_available") val emailAvailable: Boolean = false,
    @SerializedName("totp_enabled") val totpEnabled: Boolean = false,
    @SerializedName("idle_minutes") val idleMinutes: Int = 15,
    @SerializedName("hide_quick_notes") val hideQuickNotes: Boolean = false,
)

data class JournalLockDeviceDto(
    val id: Int,
    val label: String = "",
    @SerializedName("created_at") val createdAt: String? = null,
    @SerializedName("last_used") val lastUsed: String? = null,
)

/** Every journal-lock POST takes some of these; nulls are left out. */
data class JournalLockBody(
    val pin: String? = null,
    val password: String? = null,
    @SerializedName("totp_code") val totpCode: String? = null,
    @SerializedName("device_token") val deviceToken: String? = null,
    val label: String? = null,
)

data class JournalUnlockRequestDto(
    val id: Int,
    val label: String = "",
    val ip: String? = null,
    @SerializedName("created_at") val createdAt: String? = null,
    @SerializedName("expires_at") val expiresAt: String? = null,
)

data class JournalUnlockRequestsResponse(
    val requests: List<JournalUnlockRequestDto> = emptyList(),
)

data class JournalSettingsBody(
    @SerializedName("hide_quick_notes") val hideQuickNotes: Boolean? = null,
)

// --- In-app update ---

// Latest available Android build, reported by the server (which proxies the
// GitHub release). `downloadUrl` points at the server's own APK endpoint.
data class VersionInfo(
    @SerializedName("version_name")  val versionName: String = "",
    @SerializedName("download_url")  val downloadUrl: String = "",
    @SerializedName("release_notes") val releaseNotes: String = "",
    @SerializedName("size")          val size: Long = 0,
)

// --- Native location push ---

data class LocationPushPayload(
    @SerializedName("device_id")  val deviceId: String,
    @SerializedName("latitude")   val latitude: Double,
    @SerializedName("longitude")  val longitude: Double,
    @SerializedName("timestamp")  val timestamp: String,   // ISO-8601 UTC
    @SerializedName("altitude")   val altitude: Double?,
    @SerializedName("accuracy")   val accuracy: Float?,
    @SerializedName("speed")      val speed: Float?,
    @SerializedName("battery")    val battery: Int?,
)

// --- Cell coverage ---

data class CellSamplePayload(
    @SerializedName("client_id")  val clientId: String,
    @SerializedName("device_id")  val deviceId: String,
    @SerializedName("timestamp")  val timestamp: String,   // ISO-8601 UTC
    @SerializedName("latitude")   val latitude: Double,
    @SerializedName("longitude")  val longitude: Double,
    @SerializedName("accuracy")   val accuracy: Float?,
    @SerializedName("rat")        val rat: String,
    @SerializedName("role")       val role: String,
    @SerializedName("sim_slot")   val simSlot: Int,
    @SerializedName("carrier")    val carrier: String?,
    @SerializedName("mcc")        val mcc: String?,
    @SerializedName("mnc")        val mnc: String?,
    @SerializedName("tac")        val tac: Int?,
    @SerializedName("cid")        val cid: Long?,
    @SerializedName("pci")        val pci: Int?,
    @SerializedName("earfcn")     val earfcn: Int?,
    @SerializedName("band")       val band: Int?,
    @SerializedName("dbm")        val dbm: Int?,
    @SerializedName("asu")        val asu: Int?,
    @SerializedName("level")      val level: Int?,
    @SerializedName("rsrq")       val rsrq: Int?,
)

data class CellPushRequest(
    @SerializedName("samples") val samples: List<CellSamplePayload>,
)

data class CellPushResponse(
    val status: String?,
    val submitted: Int?,
    /** How many rows the server actually stored. The uploader reads this rather
     *  than trusting the 2xx: the server skips rows it cannot parse and still
     *  answers 200, so a status code alone is not proof the batch landed. */
    val accepted: Int?,
    val skipped: Int?,
)

data class LocationPushResponse(
    val status: String,
    @SerializedName("location_id") val locationId: Long?,
    val device: String?,
)

data class LocationBatchPushResponse(
    val status: String,
    val accepted: Int = 0,
    val submitted: Int = 0,
    /** Points the server can never store; absent on older servers. */
    val rejected: Int = 0,
)

// --- Journals ---

data class JournalListItem(
    val date: String = "",
    val title: String = "",
    val snippet: String = "",
    val mood: String = "",
    val weather: String = "",
    @SerializedName("is_favorite") val isFavorite: Boolean = false,
    @SerializedName("photo_count") val photoCount: Int = 0,
    val cover: String? = null,
    @SerializedName("word_count") val wordCount: Int = 0,
    @SerializedName("location_name") val locationName: String? = null,
    @SerializedName("quick_note") val quickNote: String? = null,
    /** Coarse [lat, lng] pairs of the day, sent for entries without a photo. */
    val track: List<List<Double>>? = null,
)

data class JournalListResponse(val entries: List<JournalListItem> = emptyList())

data class JournalStatsResponse(
    @SerializedName("current_streak") val currentStreak: Int = 0,
    @SerializedName("longest_streak") val longestStreak: Int = 0,
    @SerializedName("total_entries") val totalEntries: Int = 0,
    @SerializedName("this_year")     val thisYear: Int = 0,
    @SerializedName("this_month")    val thisMonth: Int = 0,
    @SerializedName("total_words")   val totalWords: Int = 0,
    @SerializedName("total_photos")  val totalPhotos: Int = 0,
    @SerializedName("entry_dates")   val entryDates: List<String> = emptyList(),
)

data class JournalPhoto(
    val id: Int = 0,
    val url: String? = null,
    val thumbnail: String? = null,
    val caption: String? = null,
    val order: Int = 0,
)

data class JournalEntryData(
    val exists: Boolean = false,
    val date: String = "",
    val title: String = "",
    val body: String = "",
    @SerializedName("quick_note")    val quickNote: String? = null,
    val mood: String = "",
    val weather: String = "",
    @SerializedName("is_favorite")   val isFavorite: Boolean = false,
    @SerializedName("location_name") val locationName: String? = null,
    /** [lng, lat] or null */
    val pin: List<Double>? = null,
    val photos: List<JournalPhoto> = emptyList(),
)

data class JournalTrack(
    /** ordered [lng, lat] pairs */
    val points: List<List<Double>> = emptyList(),
    @SerializedName("point_count") val pointCount: Int = 0,
    @SerializedName("distance_km") val distanceKm: Double = 0.0,
    val cities: List<String> = emptyList(),
    /** [lng, lat] or null */
    val centroid: List<Double>? = null,
)

data class JournalDetailResponse(
    val entry: JournalEntryData = JournalEntryData(),
    val track: JournalTrack = JournalTrack(),
    /** Recorded activities that started that day, oldest first. */
    val activities: List<ActivityDto> = emptyList(),
)

data class JournalSaveRequest(
    val title: String? = null,
    val body: String? = null,
    /** Null leaves the day's quick note as it is (Gson drops null fields). */
    @SerializedName("quick_note") val quickNote: String? = null,
    val mood: String? = null,
    val weather: String? = null,
    @SerializedName("is_favorite") val isFavorite: Boolean? = null,
)

// --- Quick notes ("what I did today") ---
// Stored on the day's journal entry, but these endpoints only ever return the
// note itself, never the journal's title or body.

data class QuickNote(
    val date: String = "",
    val note: String = "",
    @SerializedName("updated_at") val updatedAt: String? = null,
)

data class QuickNotesResponse(val notes: List<QuickNote> = emptyList())

data class QuickNoteSaveRequest(val note: String)

data class JournalPhotosResponse(
    val status: String = "",
    val photos: List<JournalPhoto> = emptyList(),
)

// --- Diagnostics ---

data class DiagGaps(
    @SerializedName("min_s")    val minS: Double? = null,
    @SerializedName("max_s")    val maxS: Double? = null,
    @SerializedName("avg_s")    val avgS: Double? = null,
    @SerializedName("median_s") val medianS: Double? = null,
    @SerializedName("p90_s")    val p90S: Double? = null,
    @SerializedName("over_60s")  val over60: Int = 0,
    @SerializedName("over_300s") val over300: Int = 0,
    @SerializedName("over_900s") val over900: Int = 0,
)

data class DiagAccuracy(
    val min: Double? = null,
    val max: Double? = null,
    val avg: Double? = null,
    val missing: Int = 0,
    @SerializedName("under_20")  val under20: Int = 0,
    @SerializedName("under_50")  val under50: Int = 0,
    @SerializedName("over_100")  val over100: Int = 0,
)

data class DiagSpeed(
    @SerializedName("min_ms") val minMs: Double? = null,
    @SerializedName("max_ms") val maxMs: Double? = null,
    @SerializedName("avg_ms") val avgMs: Double? = null,
    val missing: Int = 0,
)

data class DiagBattery(val min: Int? = null, val max: Int? = null)

data class DiagTimeline(
    val points: List<Int> = emptyList(),
    val coverage: List<Double> = emptyList(),
)

data class DiagSpan(
    val start: String? = null,
    val end: String? = null,
    val human: String? = null,
)

data class DiagnosticsResponse(
    val count: Int = 0,
    val error: String? = null,
    @SerializedName("points_per_hour") val pointsPerHour: Double? = null,
    @SerializedName("distance_km")     val distanceKm: Double? = null,
    val span: DiagSpan = DiagSpan(),
    val timeline: DiagTimeline = DiagTimeline(),
    val gaps: DiagGaps = DiagGaps(),
    val accuracy: DiagAccuracy = DiagAccuracy(),
    val speed: DiagSpeed = DiagSpeed(),
    val battery: DiagBattery = DiagBattery(),
)

// --- Search ---

data class SearchCity(
    val city: String = "",
    val state: String = "",
)

data class SearchDay(
    val date: String = "",
    val count: Int = 0,
    @SerializedName("first_ts") val firstTs: String? = null,
    @SerializedName("last_ts")  val lastTs: String? = null,
    @SerializedName("time_spent") val timeSpent: Int = 0,
    val cities: List<SearchCity> = emptyList(),
    val devices: List<String> = emptyList(),
)

data class SearchPlace(
    @SerializedName("place_name") val placeName: String = "",
    val lat: Double = 0.0,
    val lng: Double = 0.0,
    val days: List<SearchDay> = emptyList(),
    @SerializedName("total_points") val totalPoints: Int = 0,
)

data class SearchResponse(
    val query: String = "",
    @SerializedName("query_type")      val queryType: String = "text",
    @SerializedName("location_results") val locationResults: List<SearchDay> = emptyList(),
    @SerializedName("total_days")      val totalDays: Int = 0,
    @SerializedName("total_points")    val totalPoints: Int = 0,
    @SerializedName("place_results")   val placeResults: List<SearchPlace> = emptyList(),
    @SerializedName("places_checked")  val placesChecked: Int = 0,
    @SerializedName("needs_download")  val needsDownload: Boolean = false,
)

// --- Health (Health Connect) ---

data class HealthSampleDto(
    val kind: String = "",
    val value: Double = 0.0,
    val start: String = "",
    val end: String = "",
    @SerializedName("zone_offset_seconds") val zoneOffsetSeconds: Int? = null,
    val source: String = "",
    @SerializedName("device_id") val deviceId: String = "",
    @SerializedName("hc_id") val hcId: String = "",
    @SerializedName("last_modified") val lastModified: String? = null,
)

data class HealthSamplesPush(
    val samples: List<HealthSampleDto> = emptyList(),
    /** hc_ids Health Connect reported as deleted, so the server drops them too. */
    val deleted: List<String> = emptyList(),
)

data class HealthWorkoutDto(
    @SerializedName("hc_id") val hcId: String = "",
    val source: String = "",
    @SerializedName("device_id") val deviceId: String = "",
    val start: String = "",
    val end: String = "",
    @SerializedName("zone_offset_seconds") val zoneOffsetSeconds: Int? = null,
    @SerializedName("exercise_type") val exerciseType: Int = 0,
    @SerializedName("exercise_slug") val exerciseSlug: String = "",
    val title: String = "",
    val notes: String = "",
    @SerializedName("duration_s") val durationS: Int = 0,
    val steps: Int? = null,
    @SerializedName("distance_m") val distanceM: Double? = null,
    @SerializedName("calories_kcal") val caloriesKcal: Double? = null,
    @SerializedName("avg_heart_rate") val avgHeartRate: Double? = null,
)

data class HealthWorkoutsPush(
    val workouts: List<HealthWorkoutDto> = emptyList(),
)

data class HealthPushResponse(
    val status: String = "",
    val submitted: Int = 0,
    val accepted: Int = 0,
    val updated: Int = 0,
    val deleted: Int = 0,
)

data class ImportedWorkoutsResponse(
    @SerializedName("hc_ids") val hcIds: List<String> = emptyList(),
)

data class HealthSourceRow(
    val source: String = "",
    val kind: String = "",
    val count: Int = 0,
    val first: String? = null,
    val last: String? = null,
)

data class HealthStatusResponse(
    val connected: Boolean = false,
    @SerializedName("sample_count")  val sampleCount: Int = 0,
    @SerializedName("workout_count") val workoutCount: Int = 0,
    val earliest: String? = null,
    val latest: String? = null,
    @SerializedName("last_workout_at") val lastWorkoutAt: String? = null,
    val sources: List<HealthSourceRow> = emptyList(),
    @SerializedName("preferred_source") val preferredSource: String = "",
)

// --- Activities (recorded rides / walks / runs) ---

/** The envelope posted on Stop. Everything else is derived server-side from the
 *  Location rows in the window, so this is all the phone has to get right. */
data class ActivityCreateRequest(
    @SerializedName("client_id") val clientId: String,
    @SerializedName("device_id") val deviceId: String,
    val kind: String,
    val title: String = "",
    val notes: String = "",
    /** ISO-8601 UTC, same format UploadWorker stamps points with. */
    val start: String,
    val end: String,
    /** A recorded track follows via [ActivityTrackChunkRequest]; the server waits
     *  for it rather than scoring the (empty) history window. */
    @SerializedName("has_track") val hasTrack: Boolean = false,
    /** Stretches the recorder was paused. [ActivityRangeDto.keep] asks the server to
     *  fill one from normal tracking; otherwise it is a gap. */
    val pauses: List<ActivityRangeDto> = emptyList(),
)

/** A time range on an activity (ISO-8601): a pause, or a cut-out section. */
data class ActivityRangeDto(
    val start: String,
    val end: String,
    val keep: Boolean? = null,
)

/** An edit. Null fields are left as they are; [cuts] replaces the whole list. */
data class ActivityUpdateRequest(
    val title: String? = null,
    val notes: String? = null,
    val kind: String? = null,
    val start: String? = null,
    val end: String? = null,
    val cuts: List<ActivityRangeDto>? = null,
)

data class ActivityUpdateResponse(
    val status: String = "",
    val changed: Boolean = false,
    val activity: ActivityDto? = null,
    val error: String? = null,
)

/** An earlier state of an edited activity, kept so the edit can be undone. */
data class ActivityVersionDto(
    val id: Int = 0,
    val number: Int = 0,
    val reason: String = "edit",
    @SerializedName("created_at") val createdAt: String = "",
    val title: String = "",
    val kind: String = "other",
    val start: String = "",
    val end: String = "",
    @SerializedName("distance_km") val distanceKm: Double? = null,
    @SerializedName("elapsed_seconds") val elapsedSeconds: Int? = null,
)

data class ActivityVersionsResponse(
    val versions: List<ActivityVersionDto> = emptyList(),
)

/**
 * One chunk of a recorded track. Rows are `[t_ms, lat, lon, alt, acc, spd]`, nulls
 * allowed for the last three. Chunks are idempotent by index server-side.
 */
data class ActivityTrackChunkRequest(
    @SerializedName("client_id") val clientId: String,
    val chunk: Int,
    val final: Boolean,
    val points: List<List<Any?>>,
)

data class ActivityTrackChunkResponse(
    val status: String? = null,
    val total: Int = 0,
    @SerializedName("next_chunk") val nextChunk: Int = 0,
    val complete: Boolean = false,
    val duplicate: Boolean = false,
    val error: String? = null,
)

data class ActivityDto(
    val id: Int = 0,
    @SerializedName("client_id") val clientId: String = "",
    val kind: String = "other",
    val title: String = "",
    val notes: String = "",
    @SerializedName("device_id") val deviceId: String = "",
    val start: String = "",
    val end: String = "",
    @SerializedName("elapsed_seconds") val elapsedSeconds: Int = 0,
    @SerializedName("moving_seconds") val movingSeconds: Int? = null,
    @SerializedName("distance_km") val distanceKm: Double? = null,
    @SerializedName("avg_speed_kmh") val avgSpeedKmh: Double? = null,
    @SerializedName("max_speed_kmh") val maxSpeedKmh: Double? = null,
    @SerializedName("elevation_gain_m") val elevationGainM: Double? = null,
    @SerializedName("elevation_loss_m") val elevationLossM: Double? = null,
    @SerializedName("point_count") val pointCount: Int = 0,
    /** Null until the server has computed stats — an activity can be saved before
     *  its points have finished uploading. */
    @SerializedName("computed_at") val computedAt: String? = null,
    @SerializedName("created_at") val createdAt: String = "",
    /** Encoded polylines (precision 5), one per gap-split segment, for the list's mini map. Null while pending. */
    val thumb: List<String>? = null,
    /** What the phone recorded; [start]/[end] are the edited window. Null without a track. */
    @SerializedName("recorded_start") val recordedStart: String? = null,
    @SerializedName("recorded_end") val recordedEnd: String? = null,
    val cuts: List<ActivityRangeDto>? = null,
    val pauses: List<ActivityRangeDto>? = null,
    /** Moves on every edit. */
    val revision: Int = 0,
    /** Only on the detail response; the list leaves them out. */
    val photos: List<ActivityPhotoDto> = emptyList(),
)

data class ActivityPhotoDto(
    val id: Int = 0,
    val url: String = "",
    val thumbnail: String = "",
    val caption: String = "",
)

data class ActivityPhotosResponse(val photos: List<ActivityPhotoDto> = emptyList())
data class ActivityPhotoResponse(val photo: ActivityPhotoDto? = null)
data class CaptionRequest(val caption: String)

/** The public link to an activity; null when it has none. */
data class ActivityShareDto(
    val url: String = "",
    @SerializedName("expires_at") val expiresAt: String? = null,
)

data class ActivityShareResponse(val share: ActivityShareDto? = null)

/** Null (left out of the JSON) means no end date. */
data class ActivityShareRequest(@SerializedName("expires_in_days") val expiresInDays: Int? = null)

data class ActivityCreateResponse(
    val status: String = "",
    val created: Boolean = false,
    val activity: ActivityDto? = null,
)

data class ActivityListResponse(
    val activities: List<ActivityDto> = emptyList(),
    val total: Int = 0,
    val offset: Int = 0,
    val limit: Int = 0,
    @SerializedName("has_more") val hasMore: Boolean = false,
)

data class ActivityDetailResponse(
    val activity: ActivityDto? = null,
)

/** Gap-split, decimated track. `speeds` is parallel to `segments` point-for-point. */
data class ActivityTrackResponse(
    val segments: List<List<List<Double>>> = emptyList(),
    val speeds: List<List<Double>> = emptyList(),
    /** Epoch seconds per vertex, parallel to [segments]. */
    val times: List<List<Double?>> = emptyList(),
    @SerializedName("point_count") val pointCount: Int = 0,
    val start: List<Double>? = null,
    val end: List<Double>? = null,
    /** Even-in-time series for the speed/elevation charts (per segment, like [segments]). */
    val chart: ActivityChartSeries? = null,
)

data class ActivityChartSeries(
    val times: List<List<Double?>>? = null,
    val speeds: List<List<Double?>>? = null,
    val elevations: List<List<Double?>>? = null,
)

// --- Family Circle (mutual location sharing + place enter/exit alerts) ---

data class FamilyMemberInfo(
    @SerializedName("user_id") val userId: Int,
    val username: String,
    @SerializedName("display_name") val displayName: String,
    val role: String,
    val accepted: Boolean,
    @SerializedName("share_location") val shareLocation: Boolean,
    @SerializedName("is_you") val isYou: Boolean,
)

data class FamilyCircleDetailResponse(
    val id: Int = 0,
    val name: String = "",
    @SerializedName("creator_id") val creatorId: Int = 0,
    @SerializedName("created_at") val createdAt: String = "",
    val members: List<FamilyMemberInfo> = emptyList(),
    /** Only populated by getFamilyCircle, not the plain create/list shape. */
    val places: List<FamilyPlaceItem> = emptyList(),
    /** Only populated by getFamilyCircles — the caller's own acceptance status. */
    val accepted: Boolean = true,
)

data class FamilyCirclesListResponse(val circles: List<FamilyCircleDetailResponse> = emptyList())

data class FamilyCircleCreateRequest(val name: String)
data class FamilyCircleRenameRequest(val name: String)
data class FamilyCircleInviteRequest(val rotate: Boolean = false)
data class FamilyCircleInviteResponse(
    val status: String = "",
    @SerializedName("invite_token") val inviteToken: String = "",
    @SerializedName("invite_url") val inviteUrl: String = "",
)

data class FamilyShareRequest(
    @SerializedName("circle_id") val circleId: Int,
    @SerializedName("share_location") val shareLocation: Boolean,
)
data class FamilyShareResponse(
    val status: String = "",
    @SerializedName("share_location") val shareLocation: Boolean = false,
)

data class FamilyPlaceItem(
    val id: Int = 0,
    @SerializedName("circle_id") val circleId: Int = 0,
    val name: String = "",
    val lat: Double = 0.0,
    val lng: Double = 0.0,
    @SerializedName("radius_m") val radiusM: Double = 150.0,
    val color: String = "",
    val notes: String = "",
    @SerializedName("creator_id") val creatorId: Int = 0,
)

data class FamilyPlacesResponse(val places: List<FamilyPlaceItem> = emptyList())

data class FamilyPlaceCreateRequest(
    val name: String,
    val lat: Double,
    val lng: Double,
    @SerializedName("radius_m") val radiusM: Double = 150.0,
    val notes: String = "",
)

/** Every field optional — the server only updates whichever keys are present. */
data class FamilyPlaceUpdateRequest(
    val name: String? = null,
    val lat: Double? = null,
    val lng: Double? = null,
    @SerializedName("radius_m") val radiusM: Double? = null,
    val notes: String? = null,
)

/** Opt-out, not opt-in (see tracker/family_tasks.py._notify) — GET reports
 *  the effective True/True defaults even before the member has ever saved
 *  a preference for this place. */
data class FamilyPlaceAlertResponse(
    @SerializedName("on_enter") val onEnter: Boolean = true,
    @SerializedName("on_exit") val onExit: Boolean = true,
)
data class FamilyPlaceAlertRequest(
    @SerializedName("on_enter") val onEnter: Boolean? = null,
    @SerializedName("on_exit") val onExit: Boolean? = null,
)

data class FamilyLatestFix(
    val lat: Double,
    val lng: Double,
    val timestamp: String,
    val battery: Double? = null,
    val speed: Double? = null,
)

data class FamilyMemberLocation(
    @SerializedName("user_id") val userId: Int,
    val username: String,
    @SerializedName("display_name") val displayName: String,
    @SerializedName("is_you") val isYou: Boolean,
    val latest: FamilyLatestFix? = null,
    /** [[lng, lat], ...] over the last ~30 minutes — same coordinate order as
     *  every other GeoJSON-flavoured payload in this app. */
    val trail: List<List<Double>> = emptyList(),
)

data class FamilyLocationsResponse(
    @SerializedName("circle_id") val circleId: Int = 0,
    val members: List<FamilyMemberLocation> = emptyList(),
)

data class FamilyPushTokenRequest(
    val token: String,
    @SerializedName("device_label") val deviceLabel: String = "",
)
data class FamilyPushTokenUnregisterRequest(val token: String)


// ── Notifications (device overlaps / phone+tracker apart) ─────────────────────

/** GET /api/notifications/ — items needing a decision, plus recently hidden ones. */
data class NotificationsResponse(
    val unread: Int = 0,
    val items: List<NotificationItem> = emptyList(),
    val hidden: List<NotificationItem> = emptyList(),
    @com.google.gson.annotations.SerializedName("tracker_devices")
    val trackerDevices: List<Int>? = null,
)

data class NotificationItem(
    val kind: String = "",
    /** "same" (duplicate track) or "apart" (only one device was carried). */
    val overlap: String? = null,
    val id: Int = 0,
    val status: String = "",
    val start: String = "",
    val end: String = "",
    @com.google.gson.annotations.SerializedName("hidden_device")
    val hiddenDevice: Int? = null,
    val devices: List<NotificationDevice> = emptyList(),
)

data class NotificationDevice(
    val id: Int = 0,
    val name: String = "",
    val points: Int = 0,
)

// ── Flights (flight log; boarding-pass scanning) ─────────────────────────────

/** One flight as GET /api/flights/ returns it. Times are UTC ISO; *_local are the
 *  wall clock at that airport ("yyyy-MM-ddTHH:mm"), what the edit form shows. */
data class FlightDto(
    val id: Int = 0,
    @SerializedName("flight_number") val flightNumber: String = "",
    val date: String = "",
    @SerializedName("airline_name") val airlineName: String = "",
    @SerializedName("airline_iata") val airlineIata: String = "",
    @SerializedName("airline_icao") val airlineIcao: String = "",
    @SerializedName("dep_iata") val depIata: String = "",
    @SerializedName("dep_icao") val depIcao: String = "",
    @SerializedName("dep_name") val depName: String = "",
    @SerializedName("dep_city") val depCity: String = "",
    @SerializedName("dep_country") val depCountry: String = "",
    @SerializedName("dep_lat") val depLat: Double? = null,
    @SerializedName("dep_lon") val depLon: Double? = null,
    @SerializedName("dep_tz") val depTz: String = "",
    @SerializedName("arr_iata") val arrIata: String = "",
    @SerializedName("arr_icao") val arrIcao: String = "",
    @SerializedName("arr_name") val arrName: String = "",
    @SerializedName("arr_city") val arrCity: String = "",
    @SerializedName("arr_country") val arrCountry: String = "",
    @SerializedName("arr_lat") val arrLat: Double? = null,
    @SerializedName("arr_lon") val arrLon: Double? = null,
    @SerializedName("arr_tz") val arrTz: String = "",
    @SerializedName("sched_dep") val schedDep: String? = null,
    @SerializedName("sched_arr") val schedArr: String? = null,
    @SerializedName("actual_dep") val actualDep: String? = null,
    @SerializedName("actual_arr") val actualArr: String? = null,
    @SerializedName("sched_dep_local") val schedDepLocal: String = "",
    @SerializedName("sched_arr_local") val schedArrLocal: String = "",
    @SerializedName("actual_dep_local") val actualDepLocal: String = "",
    @SerializedName("actual_arr_local") val actualArrLocal: String = "",
    @SerializedName("aircraft_model") val aircraftModel: String = "",
    val registration: String = "",
    val seat: String = "",
    @SerializedName("seat_class") val seatClass: String = "",
    @SerializedName("seat_type") val seatType: String = "",
    val reason: String = "",
    val notes: String = "",
    @SerializedName("distance_km") val distanceKm: Double? = null,
    val source: String = "",
    @SerializedName("fr24_url") val fr24Url: String = "",
    @SerializedName("booking_ref") val bookingRef: String = "",
    @SerializedName("passenger_name") val passengerName: String = "",
    @SerializedName("checkin_seq") val checkinSeq: String = "",
    @SerializedName("ticket_number") val ticketNumber: String = "",
    @SerializedName("frequent_flyer") val frequentFlyer: String = "",
    @SerializedName("bcbp_raw") val bcbpRaw: String = "",
    @SerializedName("has_boarding_pass_image") val hasBoardingPassImage: Boolean = false,
    /** A recorded GPS track (phone or imported KML) is linked to this flight. */
    @SerializedName("has_track") val hasTrack: Boolean = false,
    @SerializedName("track_distance_km") val trackDistanceKm: Double? = null,
    /** False once the user unlinked the track; saving then stops re-matching. */
    @SerializedName("track_auto") val trackAuto: Boolean = true,
    /** The aircraft's Mode S (ICAO 24-bit) address, which OpenSky indexes by. */
    val icao24: String = "",
    @SerializedName("has_opensky_track") val hasOpenskyTrack: Boolean = false,
    @SerializedName("opensky_status") val openskyStatus: String = "",
    @SerializedName("opensky_message") val openskyMessage: String = "",
    /** "recorded" (own points or uploaded KML) beats "opensky"; "" = neither. */
    @SerializedName("track_source") val trackSource: String = "",
)

/** GET /api/flights/tracks/ — flight id -> recorded track as [[lon, lat], ...],
 *  longitudes unwrapped across the date line (may exceed ±180). */
data class FlightTracksResponse(
    val tracks: Map<String, List<List<Double>>> = emptyMap(),
    /** flight id -> "recorded" | "opensky" */
    val sources: Map<String, String> = emptyMap(),
)

/** GET /api/flights/<id>/track/points/ — the one track that flight's map shows. */
data class FlightTrackPointsResponse(
    val source: String = "",
    val coords: List<List<Double>> = emptyList(),
    /** The Location behind each of [coords], for a recorded track only (empty for OpenSky). */
    val ids: List<Int> = emptyList(),
)

data class FlightKmlResponse(
    val flight: FlightDto? = null,
    val imported: Int = 0,
    val error: String? = null,
    /** Fields a Flightradar24 KML's header filled in (only blank ones). */
    val filled: List<String> = emptyList(),
    /** Set when the KML describes a different route. */
    val warning: String? = null,
)

data class FlightMatchResponse(val matched: Int = 0)

data class FlightsResponse(
    val flights: List<FlightDto> = emptyList(),
    /** Null from a server that predates the field: unknown, so the app tries. */
    @SerializedName("lookup_enabled") val lookupEnabled: Boolean? = null,
)

data class FlightResponse(
    val flight: FlightDto? = null,
    /** Set when a staged track change could not be applied on save. */
    @SerializedName("track_note") val trackNote: String? = null,
)

/** A track preview: nothing is stored until the flight is saved with [token]. */
data class FlightTrackPreview(
    val source: String = "",
    val coords: List<List<Double>> = emptyList(),
    val token: String? = null,
    val message: String = "",
    val icao24: String = "",
    /** OpenSky previews with no track: why ("pending" = too soon, not a failure). */
    val status: String = "",
    val km: Double? = null,
    /** What a Flightradar24 file says the flight is, for an empty form. */
    val flight: FlightDto? = null,
    val error: String? = null,
    /** File previews checked against the form: false = not this flight. */
    val matches: Boolean? = null,
    val mismatch: String? = null,
    /** "Use existing locations" found the route only on another day. */
    @SerializedName("other_day") val otherDay: OtherDayRecording? = null,
)

data class OtherDayRecording(val date: String = "", val days: Int = 0, val message: String = "")

/** GET /api/flights/lookup/ — AeroDataBox legs, in FlightDto's shape (UTC times). */
data class FlightLookupResponse(val legs: List<FlightDto> = emptyList(), val error: String? = null)

// --- Map layers (fog of war, filled gaps, my places) ---

/** Every ~110 m cell ever visited, as flat `[gy, gx, gy, gx, …]` grid indices
 *  (`round(lat * perDeg)`, `round(lng * perDeg)`). Whole history, cached 1 h. */
data class FogResponse(
    val cells: List<Int> = emptyList(),
    @SerializedName("per_deg") val perDeg: Int = 1000,
)

/** Points the map editor filled in, one dashed line per edit. */
data class InferredResponse(val batches: List<InferredBatch> = emptyList())

data class InferredBatch(
    val id: Int = 0,
    @SerializedName("device_id") val deviceId: String = "",
    /** `[lng, lat]` pairs, in time order. */
    val coords: List<List<Double>> = emptyList(),
)

data class MapPlacesResponse(val places: List<MapPlace> = emptyList())

data class MapPlace(
    val id: Int = 0,
    val name: String = "",
    val lat: Double = 0.0,
    val lng: Double = 0.0,
    @SerializedName("radius_m") val radiusM: Double = 150.0,
    val color: String = "",
)

// --- Health data views (the web Health page, on the phone) ---

data class HealthBucket(
    val key: String = "",
    val start: String = "",
    val end: String = "",
    val days: Int = 1,
    val steps: Double = 0.0,
    val distance: Double = 0.0,
    @SerializedName("calories_active") val caloriesActive: Double = 0.0,
)

data class HealthTotals(
    val steps: Double = 0.0,
    @SerializedName("distance_m") val distanceM: Double = 0.0,
    @SerializedName("calories_active") val caloriesActive: Double = 0.0,
    @SerializedName("active_days") val activeDays: Int = 0,
    @SerializedName("avg_steps") val avgSteps: Double = 0.0,
)

data class HealthDailyResponse(
    val granularity: String = "day",
    val buckets: List<HealthBucket> = emptyList(),
    val totals: HealthTotals = HealthTotals(),
)

data class HealthWorkoutRow(
    val id: Int = 0,
    val title: String = "",
    @SerializedName("exercise_slug") val exerciseSlug: String = "",
    val start: String = "",
    @SerializedName("duration_s") val durationS: Int? = null,
    @SerializedName("distance_m") val distanceM: Double? = null,
    @SerializedName("calories_kcal") val caloriesKcal: Double? = null,
    @SerializedName("avg_heart_rate") val avgHeartRate: Double? = null,
)

data class HealthDayResponse(
    val date: String = "",
    val hourly: Map<String, List<Double>> = emptyMap(),
    val totals: Map<String, Double> = emptyMap(),
    val workouts: List<HealthWorkoutRow> = emptyList(),
)


// --- Achievements ---

data class AchLevel(
    val level: Int = 1,
    val title: String = "",
    val xp: Int = 0,
    @SerializedName("level_xp") val levelXp: Int = 0,
    @SerializedName("next_xp") val nextXp: Int = 0,
    val progress: Double = 0.0,
)

data class AchBadge(
    val id: String = "",
    val name: String = "",
    /** Key into the web's icon set; the app maps it to a Material icon. */
    val icon: String = "",
    val group: String = "",
    val unit: String = "",
    val blurb: String = "",
    val tiers: List<Double> = emptyList(),
    val value: Double? = null,
    /** 0 = locked, 1..4 = bronze..platinum. */
    val tier: Int = 0,
    val next: Double? = null,
    val progress: Double = 0.0,
    val available: Boolean = false,
)

data class AchGroup(val id: String = "", val name: String = "")

data class AchRecent(
    val badge: String = "",
    val tier: Int = 0,
    val at: String? = null,
    val name: String = "",
    val icon: String = "",
)

data class AchGame(
    val level: AchLevel = AchLevel(),
    val badges: List<AchBadge> = emptyList(),
    val groups: List<AchGroup> = emptyList(),
    val unlocked: Int = 0,
    val total: Int = 0,
    @SerializedName("tiers_earned") val tiersEarned: Int = 0,
    @SerializedName("max_tiers") val maxTiers: Int = 0,
    val recent: List<AchRecent> = emptyList(),
    val almost: List<String> = emptyList(),
)

data class AchJob(val status: String = "", val stage: String? = null, val pct: Double? = null)

/** `status` is "pending" while the first scan runs (then [game] is null) and "ready" after. */
data class AchievementsResponse(
    val status: String = "",
    val game: AchGame? = null,
    @SerializedName("computed_at") val computedAt: String? = null,
    val job: AchJob? = null,
    // The sections below come only from /api/achievements/app/; on an older
    // server (badges only, ?only=game) they stay null and are not drawn.
    val metrics: AchMetrics? = null,
    val explorer: AchExplorer? = null,
    val places: AchPlaces? = null,
    val speed: AchSpeed? = null,
    val distance: AchDistance? = null,
    val extremes: AchExtremes? = null,
    @SerializedName("big_days") val bigDays: AchBigDays? = null,
    val years: AchYears? = null,
)

// ── Achievements sections (tracker/achievement_tasks.py, same keys as the web page) ──

data class AchMetrics(
    val cells: Long? = null,
    val towns: Int? = null,
    @SerializedName("home_state_town_pct") val homeStateTownPct: Double? = null,
)

data class AchCountry(val cc: String = "", val name: String = "", val days: Int = 0, val first: String? = null)

data class AchStateRow(
    val state: String = "",
    val visited: Boolean = false,
    @SerializedName("place_v") val placeV: Int = 0,
    @SerializedName("place_t") val placeT: Int = 0,
    @SerializedName("cousub_v") val cousubV: Int = 0,
    @SerializedName("cousub_t") val cousubT: Int = 0,
    @SerializedName("county_v") val countyV: Int = 0,
    @SerializedName("county_t") val countyT: Int = 0,
)

data class AchUs(
    @SerializedName("states_v") val statesV: Int = 0,
    @SerializedName("states_t") val statesT: Int = 0,
    @SerializedName("states_pct") val statesPct: Double? = null,
    val states: List<String> = emptyList(),
    @SerializedName("towns_v") val townsV: Int = 0,
    @SerializedName("towns_t") val townsT: Int = 0,
    @SerializedName("towns_pct") val townsPct: Double? = null,
    @SerializedName("cousub_v") val cousubV: Int = 0,
    @SerializedName("cousub_t") val cousubT: Int = 0,
    @SerializedName("counties_v") val countiesV: Int = 0,
    @SerializedName("counties_t") val countiesT: Int = 0,
    @SerializedName("counties_pct") val countiesPct: Double? = null,
    @SerializedName("has_towns") val hasTowns: Boolean = false,
    @SerializedName("has_counties") val hasCounties: Boolean = false,
    @SerializedName("home_state") val homeState: String? = null,
    val rows: List<AchStateRow> = emptyList(),
)

data class AchAbroad(
    val cc: String = "",
    val name: String = "",
    val days: Int = 0,
    val detailed: Boolean = false,
    @SerializedName("needs_days") val needsDays: Int = 0,
    @SerializedName("adm1_v") val adm1V: Int = 0,
    @SerializedName("adm1_t") val adm1T: Int = 0,
    @SerializedName("adm1_pct") val adm1Pct: Double? = null,
    @SerializedName("adm2_v") val adm2V: Int = 0,
    @SerializedName("adm2_t") val adm2T: Int = 0,
    @SerializedName("adm2_pct") val adm2Pct: Double? = null,
    @SerializedName("visited_regions") val visitedRegions: List<String> = emptyList(),
)

data class AchExplorer(
    val countries: List<AchCountry> = emptyList(),
    @SerializedName("countries_v") val countriesV: Int = 0,
    @SerializedName("countries_t") val countriesT: Int = 0,
    @SerializedName("countries_pct") val countriesPct: Double? = null,
    val us: AchUs? = null,
    val abroad: List<AchAbroad> = emptyList(),
    @SerializedName("min_days") val minDays: Int = 0,
)

data class AchPlace(
    val name: String = "",
    val visits: Int = 0,
    val hours: Double = 0.0,
    val city: String = "",
    val lat: Double? = null,
    val lon: Double? = null,
)

data class AchChain(val name: String = "", val branches: Int = 0, val visits: Int = 0)

data class AchCommute(val from: String = "", val to: String = "", val count: Int = 0, val back: Int = 0)

data class AchPlaces(
    @SerializedName("has_visits") val hasVisits: Boolean = false,
    val distinct: Int = 0,
    val regulars: Int = 0,
    @SerializedName("new_this_year") val newThisYear: Int = 0,
    /** store, grocery, cafe, food, bar, fuel, park, culture, beach. */
    val tops: Map<String, List<AchPlace>> = emptyMap(),
    val overall: List<AchPlace> = emptyList(),
    val chains: List<AchChain> = emptyList(),
    val commute: AchCommute? = null,
)

data class AchSpeedPoint(val kmh: Double = 0.0, val ts: String? = null, val lat: Double? = null, val lon: Double? = null)

data class AchSpeed(
    val max: AchSpeedPoint? = null,
    @SerializedName("by_mode") val byMode: Map<String, AchSpeedPoint> = emptyMap(),
    val plane: AchSpeedPoint? = null,
)

data class AchBestDay(val date: String = "", val km: Double = 0.0)

data class AchDistance(
    @SerializedName("total_km") val totalKm: Double = 0.0,
    @SerializedName("earth_laps") val earthLaps: Double = 0.0,
    @SerializedName("moon_pct") val moonPct: Double = 0.0,
    @SerializedName("avg_day_km") val avgDayKm: Double = 0.0,
    @SerializedName("best_day") val bestDay: AchBestDay? = null,
    @SerializedName("move_streak") val moveStreak: Int? = null,
)

data class AchExtreme(val v: Double = 0.0, val lat: Double? = null, val lon: Double? = null, val place: String? = null, val ts: String? = null)

data class AchExtremes(
    val n: AchExtreme? = null,
    val s: AchExtreme? = null,
    val e: AchExtreme? = null,
    val w: AchExtreme? = null,
    val hi: AchExtreme? = null,
    val lo: AchExtreme? = null,
    val far: AchExtreme? = null,
)

data class AchBigDay(val date: String = "", val count: Int = 0, val items: List<String> = emptyList())

data class AchBigDays(val towns: AchBigDay? = null, val states: AchBigDay? = null, val countries: AchBigDay? = null)

data class AchYearRow(
    val year: Int = 0,
    val km: Double = 0.0,
    val towns: Int = 0,
    @SerializedName("new_towns") val newTowns: Int = 0,
    val countries: Int = 0,
    @SerializedName("best_day_km") val bestDayKm: Double = 0.0,
)

data class AchBusiestMonth(val year: Int = 0, val month: Int = 0, val km: Double = 0.0)

data class AchYears(
    val rows: List<AchYearRow> = emptyList(),
    val seasons: Map<String, Double> = emptyMap(),
    @SerializedName("busiest_month") val busiestMonth: AchBusiestMonth? = null,
    @SerializedName("personal_bests") val personalBests: List<String> = emptyList(),
    @SerializedName("ytd_km") val ytdKm: Double = 0.0,
    @SerializedName("last_ytd_km") val lastYtdKm: Double = 0.0,
)

/** /api/achievements/intro/: visited places' outlines for the opening animation. */
data class IntroOutlinesResponse(
    val status: String = "",
    @SerializedName("computed_at") val computedAt: String? = null,
    val places: List<IntroPlaceDto> = emptyList(),
)

data class IntroPlaceDto(
    val name: String = "",
    /** country | state | region */
    val kind: String = "",
    /** The outline as `[[lon, lat], …]`. */
    val ring: List<List<Double>> = emptyList(),
)
