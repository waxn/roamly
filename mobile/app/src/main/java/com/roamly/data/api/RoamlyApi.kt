package com.roamly.data.api

import okhttp3.ResponseBody
import retrofit2.Response
import retrofit2.http.Body
import retrofit2.http.DELETE
import retrofit2.http.Field
import retrofit2.http.FormUrlEncoded
import retrofit2.http.GET
import retrofit2.http.Multipart
import retrofit2.http.POST
import retrofit2.http.Part
import retrofit2.http.Path
import retrofit2.http.Query
import retrofit2.http.Streaming

interface RoamlyApi {

    // --- Auth ---

    @FormUrlEncoded
    @POST("login/")
    suspend fun login(
        @Field("username") username: String,
        @Field("password") password: String,
        @Field("csrfmiddlewaretoken") csrfToken: String,
    ): Response<ResponseBody>

    /** Idempotent: returns the account's single durable tracking key, minting one
     *  only if none exists. Used to set up tracking from the app without ever
     *  creating duplicate keys. */
    @POST("api/keys/app/")
    suspend fun ensureAppApiKey(): Response<ApiKeyResponse>

    /** The user's optional Mapbox token (set on the web). Read-only here — the
     *  app uses it to render Mapbox basemaps but never changes it. */
    @GET("api/profile/mapbox-token/")
    suspend fun getMapboxToken(): Response<MapboxTokenResponse>

    // --- Notifications: device overlaps / phone + tracker apart ---

    @GET("api/notifications/")
    suspend fun getNotifications(): Response<NotificationsResponse>

    /** Hide [body]["device_id"]'s points for the overlap window. */
    @POST("api/notifications/overlap/{id}/hide/")
    suspend fun hideOverlap(@Path("id") id: Int, @Body body: Map<String, Int>): Response<ResponseBody>

    /** Keep both tracks; the window is never offered again. */
    @POST("api/notifications/overlap/{id}/dismiss/")
    suspend fun dismissOverlap(@Path("id") id: Int, @Body body: Map<String, String>): Response<ResponseBody>

    @POST("api/notifications/overlap/{id}/unhide/")
    suspend fun unhideOverlap(@Path("id") id: Int, @Body body: Map<String, String>): Response<ResponseBody>

    // --- AI "Ask" ---

    /** Whether the user has AI Ask enabled/configured — gates the Ask tab. */
    /** The distance unit chosen on the web ("kmh" / "mph"; blank when never chosen). */
    @GET("api/profile/distance-unit/")
    suspend fun getDistanceUnit(): Response<DistanceUnitResponse>

    @GET("api/profile/ai-config/")
    suspend fun getAiConfig(): Response<AiConfigResponse>

    /** One Ask turn: full message history in, assistant reply out. */
    @POST("api/ask/")
    suspend fun askChat(@Body payload: AskRequest): Response<AskResponse>

    // --- In-app update ---

    /** Latest available Android build (server proxies the GitHub release).
     *  [test] = 1 includes test builds; null (left out of the URL) does not. */
    @GET("api/mobile/version/")
    suspend fun getLatestVersion(@Query("test") test: Int? = null): Response<VersionInfo>

    /** Download the latest signed APK. `@Streaming` so the body isn't buffered
     *  fully in memory. */
    @Streaming
    @GET("api/mobile/apk/")
    suspend fun downloadApk(@Query("test") test: Int? = null): Response<ResponseBody>

    // --- Push location (native tracker) ---

    @POST("api/push/")
    suspend fun pushLocation(@Body payload: LocationPushPayload): Response<LocationPushResponse>

    /** Batch-upload up to 500 points in one request. Falls back to [pushLocation]
     *  if the server returns 404/405 (older instance without the endpoint). */
    @POST("api/push/batch/")
    suspend fun pushLocationBatch(@Body payload: List<LocationPushPayload>): Response<LocationBatchPushResponse>

    // --- Cell coverage ---

    /** Upload a batch of cell-tower observations. There is deliberately no
     *  single-sample fallback: an older server simply does not have this
     *  endpoint, and the uploader treats that as "drop the batch" rather than
     *  letting the phone's table grow without bound. */
    @POST("api/cells/push/")
    suspend fun pushCellSamples(@Body body: CellPushRequest): Response<CellPushResponse>

    /** Battery logging snapshots (tracking/BatteryLog). The body is the JSON the
     *  phone buffered, sent as-is; the answer is only read for its status. */
    @POST("api/battery/push/")
    suspend fun pushBatterySamples(@Body body: okhttp3.RequestBody): Response<ResponseBody>

    // --- Locations ---

    @GET("api/locations/")
    suspend fun getLocations(
        @Query("hours") hours: Int? = null,
        @Query("start_date") startDate: String? = null,
        @Query("end_date") endDate: String? = null,
        @Query("all") all: Int? = null,
        @Query("limit") limit: Int = 50000,
        @Query("min_lat") minLat: Double? = null,
        @Query("max_lat") maxLat: Double? = null,
        @Query("min_lng") minLng: Double? = null,
        @Query("max_lng") maxLng: Double? = null,
        @Query("sort_key") sortKey: String? = null,
        @Query("sort_dir") sortDir: String? = null,
        @Query("before_value") beforeValue: String? = null,
        @Query("before_id") beforeId: Int? = null,
    ): Response<LocationsResponse>

    /** Same /api/locations/ endpoint as [getLocations], read as the flat
     *  one-row-per-point `locations` array for the raw Location Data table.
     *  Sort/filter/cursor params mirror the web /data/ page exactly. */
    @GET("api/locations/")
    suspend fun getLocationsTable(
        @Query("hours") hours: Int? = null,
        @Query("all") all: Int? = null,
        @Query("device_id") deviceId: String? = null,
        @Query("limit") limit: Int = 1000,
        @Query("offset") offset: Int? = null,
        @Query("sort_key") sortKey: String? = null,
        @Query("sort_dir") sortDir: String? = null,
        @Query("before_value") beforeValue: String? = null,
        @Query("before_id") beforeId: Int? = null,
    ): Response<LocationTableResponse>

    /** The raw-data sources this account has rows in (web /data/ selector). */
    @GET("api/data/sources/")
    suspend fun getRawSources(): Response<RawSourcesResponse>

    /** One page of a non-location raw source, newest first, read-only. */
    @GET("api/data/source/{key}/")
    suspend fun getRawSource(
        @Path("key") key: String,
        @Query("hours") hours: Int? = null,
        @Query("all") all: Int? = null,
        @Query("device_id") deviceId: String? = null,
        @Query("before_value") beforeValue: String? = null,
        @Query("before_id") beforeId: Int? = null,
    ): Response<RawSourceResponse>

    /** Delete a single GPS point (ownership-scoped server-side). HTTP DELETE +
     *  csrf-exempt, so the session cookie alone authorises it. */
    @DELETE("api/locations/{id}/delete/")
    suspend fun deleteLocation(@Path("id") id: Int): Response<ResponseBody>

    @GET("api/fog/")
    suspend fun getFog(): Response<FogResponse>

    @GET("api/inferred/")
    suspend fun getInferred(
        @Query("hours") hours: Int? = null,
        @Query("start_date") startDate: String? = null,
        @Query("end_date") endDate: String? = null,
        @Query("all") all: Int? = null,
    ): Response<InferredResponse>

    @GET("api/places/")
    suspend fun getMapPlaces(): Response<MapPlacesResponse>

    @GET("api/track/")
    suspend fun getTrack(
        @Query("hours") hours: Int? = null,
        @Query("start_date") startDate: String? = null,
        @Query("end_date") endDate: String? = null,
        @Query("all") all: Int? = null,
    ): Response<TrackResponse>

    // --- Stats ---

    @GET("api/stats/")
    suspend fun getStats(
        @Query("hours") hours: Int? = null,
        @Query("start_date") startDate: String? = null,
        @Query("end_date") endDate: String? = null,
        @Query("all") all: Int? = null,
    ): Response<StatsResponse>

    /** Gated distance per local day (or hour); the Stats distance chart and heatmap. */
    @GET("api/distance/")
    suspend fun getDistance(
        @Query("all") all: Int? = 1,
        @Query("granularity") granularity: String? = "daily",
    ): Response<DistanceResponse>

    /** Distance and time split by transport mode. */
    @GET("api/transport/breakdown/")
    suspend fun getTransport(
        @Query("all") all: Int? = 1,
        @Query("start_date") startDate: String? = null,
        @Query("end_date") endDate: String? = null,
    ): Response<TransportResponse>

    @GET("api/visits/")
    suspend fun getVisits(
        @Query("start_date") startDate: String? = null,
        @Query("end_date") endDate: String? = null,
    ): Response<VisitsResponse>

    @GET("api/search/")
    suspend fun search(
        @Query("q") q: String,
        @Query("mode") mode: String = "text",
    ): Response<SearchResponse>

    @GET("api/stats/yearly/")
    suspend fun getYearlyOverview(): Response<YearlyOverviewResponse>

    @GET("api/diagnostics/location/")
    suspend fun getDiagnostics(
        @Query("device_id") deviceId: String? = null,
        @Query("hours") hours: Int? = null,
        @Query("all") all: Int? = null,
    ): Response<DiagnosticsResponse>

    // --- Trips ---

    @GET("api/trips/")
    suspend fun getTrips(): Response<TripsListResponse>

    @GET("api/trips/{id}/")
    suspend fun getTrip(@Path("id") id: Int): Response<TripResponse>

    @FormUrlEncoded
    @POST("api/trips/create/")
    suspend fun createTrip(
        @Field("name") name: String,
        @Field("description") description: String?,
        @Field("device_id") deviceId: String,
        @Field("start_time") startTime: String,
        @Field("end_time") endTime: String,
    ): Response<ResponseBody>

    @POST("api/trips/{id}/delete/")
    suspend fun deleteTrip(@Path("id") id: Int): Response<ResponseBody>

    @POST("api/trips/{id}/toggle-public/")
    suspend fun toggleTripPublic(@Path("id") id: Int): Response<ResponseBody>

    @GET("api/trips/{id}/timeline/")
    suspend fun getTripTimeline(@Path("id") id: Int): Response<TimelineResponse>

    @Multipart
    @POST("api/trips/{id}/blurbs/create/")
    suspend fun createTripBlurb(
        @Path("id") tripId: Int,
        @Part("text") text: okhttp3.RequestBody,
        @Part("title") title: okhttp3.RequestBody,
        @Part("rating") rating: okhttp3.RequestBody,
        @Part("category") category: okhttp3.RequestBody,
        @Part("location_name") locationName: okhttp3.RequestBody,
        @Part photos: List<okhttp3.MultipartBody.Part>,
    ): Response<CreateBlurbResponse>

    @POST("api/trips/{tripId}/blurbs/{blurbId}/delete/")
    suspend fun deleteTripBlurb(
        @Path("tripId") tripId: Int,
        @Path("blurbId") blurbId: Int,
    ): Response<ResponseBody>

    @GET("api/trips/{tripId}/blurbs/{blurbId}/comments/")
    suspend fun getTripComments(
        @Path("tripId") tripId: Int,
        @Path("blurbId") blurbId: Int,
    ): Response<CommentsResponse>

    @POST("api/trips/{tripId}/blurbs/{blurbId}/comments/create/")
    suspend fun createTripComment(
        @Path("tripId") tripId: Int,
        @Path("blurbId") blurbId: Int,
        @Body request: CreateCommentRequest,
    ): Response<ResponseBody>

    @POST("api/trips/{tripId}/comments/{commentId}/delete/")
    suspend fun deleteTripComment(
        @Path("tripId") tripId: Int,
        @Path("commentId") commentId: Int,
    ): Response<ResponseBody>

    @POST("api/trips/{id}/milestones/create/")
    suspend fun createTripMilestone(
        @Path("id") tripId: Int,
        @Body request: CreateMilestoneRequest,
    ): Response<ResponseBody>

    @POST("api/trips/{id}/milestones/{milestoneId}/delete/")
    suspend fun deleteTripMilestone(
        @Path("id") tripId: Int,
        @Path("milestoneId") milestoneId: Int,
    ): Response<ResponseBody>

    @POST("api/trips/{id}/members/add/")
    suspend fun addTripMember(
        @Path("id") tripId: Int,
        @Body request: AddMemberRequest,
    ): Response<ResponseBody>

    @POST("api/trips/{id}/members/{userId}/remove/")
    suspend fun removeTripMember(
        @Path("id") tripId: Int,
        @Path("userId") userId: Int,
    ): Response<ResponseBody>

    @POST("api/trips/{id}/invite/")
    suspend fun tripInvite(
        @Path("id") tripId: Int,
        @Body request: InviteRequest,
    ): Response<InviteResponse>

    // --- Adventure Day Log ---

    @POST("api/trips/{id}/days/{date}/create/")
    suspend fun createDayNote(
        @Path("id") tripId: Int,
        @Path("date") date: String,
    ): Response<DayNoteResponse>

    @POST("api/trips/{id}/days/note/{noteId}/")
    suspend fun saveDayNote(
        @Path("id") tripId: Int,
        @Path("noteId") noteId: Int,
        @Body request: SaveDayNoteRequest,
    ): Response<DayNoteResponse>

    @Multipart
    @POST("api/trips/{id}/days/note/{noteId}/photos/")
    suspend fun uploadDayNotePhotos(
        @Path("id") tripId: Int,
        @Path("noteId") noteId: Int,
        @Part photos: List<okhttp3.MultipartBody.Part>,
    ): Response<DayNoteResponse>

    @POST("api/trips/{id}/days/photos/{photoId}/delete/")
    suspend fun deleteDayNotePhoto(
        @Path("id") tripId: Int,
        @Path("photoId") photoId: Int,
    ): Response<ResponseBody>

    @POST("api/trips/{id}/days/note/{noteId}/delete/")
    suspend fun deleteDayNote(
        @Path("id") tripId: Int,
        @Path("noteId") noteId: Int,
    ): Response<ResponseBody>

    // --- Adventure Itinerary (planned stops) ---

    @POST("api/trips/{id}/plan/create/")
    suspend fun createPlannedStop(
        @Path("id") tripId: Int,
        @Body request: PlannedStopRequest,
    ): Response<PlannedStopResponse>

    @POST("api/trips/{id}/plan/{stopId}/update/")
    suspend fun updatePlannedStop(
        @Path("id") tripId: Int,
        @Path("stopId") stopId: Int,
        @Body request: PlannedStopRequest,
    ): Response<PlannedStopResponse>

    @POST("api/trips/{id}/plan/{stopId}/delete/")
    suspend fun deletePlannedStop(
        @Path("id") tripId: Int,
        @Path("stopId") stopId: Int,
    ): Response<ResponseBody>

    // --- Journals ---

    @GET("api/journals/")
    suspend fun getJournals(
        @Query("year") year: Int? = null,
        @Query("month") month: Int? = null,
        @Query("tz") tz: Int? = null,
    ): Response<JournalListResponse>

    @GET("api/journals/stats/")
    suspend fun getJournalStats(): Response<JournalStatsResponse>

    @GET("api/journals/{date}/")
    suspend fun getJournalDetail(@Path("date") date: String): Response<JournalDetailResponse>

    @POST("api/journals/{date}/save/")
    suspend fun saveJournal(
        @Path("date") date: String,
        @Body body: JournalSaveRequest,
    ): Response<ResponseBody>

    @POST("api/journals/{date}/delete/")
    suspend fun deleteJournal(@Path("date") date: String): Response<ResponseBody>

    @Multipart
    @POST("api/journals/{date}/photos/")
    suspend fun uploadJournalPhotos(
        @Path("date") date: String,
        @Part photos: List<okhttp3.MultipartBody.Part>,
    ): Response<JournalPhotosResponse>

    @POST("api/journals/photos/{id}/delete/")
    suspend fun deleteJournalPhoto(@Path("id") id: Int): Response<ResponseBody>

    // --- Journal lock (tracker/journal_lock_views.py) ---

    @GET("api/journals/lock/")
    suspend fun journalLockState(): Response<JournalLockState>

    @POST("api/journals/lock/setup/")
    suspend fun journalLockSetup(@Body body: JournalLockBody): Response<ResponseBody>

    @POST("api/journals/lock/disable/")
    suspend fun journalLockDisable(@Body body: JournalLockBody): Response<ResponseBody>

    @POST("api/journals/lock/unlock/")
    suspend fun journalUnlock(@Body body: JournalLockBody): Response<ResponseBody>

    @POST("api/journals/lock/relock/")
    suspend fun journalRelock(@Body body: JournalLockBody = JournalLockBody()): Response<ResponseBody>

    @POST("api/journals/lock/devices/enroll/")
    suspend fun journalLockEnroll(@Body body: JournalLockBody): Response<ResponseBody>

    @GET("api/journals/lock/requests/")
    suspend fun journalUnlockRequests(): Response<JournalUnlockRequestsResponse>

    @POST("api/journals/lock/request/{id}/approve/")
    suspend fun journalUnlockApprove(@Path("id") id: Int, @Body body: JournalLockBody): Response<ResponseBody>

    @POST("api/journals/lock/request/{id}/deny/")
    suspend fun journalUnlockDeny(@Path("id") id: Int, @Body body: JournalLockBody = JournalLockBody()): Response<ResponseBody>

    @POST("api/journals/pin-reset/")
    suspend fun journalPinReset(@Body body: JournalLockBody = JournalLockBody()): Response<ResponseBody>

    @POST("api/journals/settings/")
    suspend fun journalSettings(@Body body: JournalSettingsBody): Response<ResponseBody>

    // --- Quick notes ("what I did today") ---

    /** Days with a note between [start] and [end] (inclusive yyyy-MM-dd, both optional), newest first. */
    @GET("api/notes/")
    suspend fun getQuickNotes(
        @Query("start") start: String? = null,
        @Query("end") end: String? = null,
    ): Response<QuickNotesResponse>

    @GET("api/notes/{date}/")
    suspend fun getQuickNote(@Path("date") date: String): Response<QuickNote>

    /** Upsert; a blank note clears it. */
    @POST("api/notes/{date}/")
    suspend fun saveQuickNote(
        @Path("date") date: String,
        @Body body: QuickNoteSaveRequest,
    ): Response<QuickNote>

    // --- Devices ---

    @GET("api/devices/")
    suspend fun getDevices(): Response<DevicesResponse>

    // --- Health (Health Connect) ---

    @POST("api/health/samples/")
    suspend fun pushHealthSamples(@Body body: HealthSamplesPush): Response<HealthPushResponse>

    @POST("api/health/workouts/import/")
    suspend fun importHealthWorkouts(@Body body: HealthWorkoutsPush): Response<HealthPushResponse>

    // --- Activities (recorded rides / walks / runs) ---

    @POST("api/activities/")
    suspend fun createActivity(@Body body: ActivityCreateRequest): Response<ActivityCreateResponse>

    @POST("api/activities/track/upload/")
    suspend fun uploadActivityTrack(@Body body: ActivityTrackChunkRequest): Response<ActivityTrackChunkResponse>

    @GET("api/activities/")
    suspend fun getActivities(
        @Query("limit") limit: Int? = null,
        @Query("offset") offset: Int? = null,
        @Query("kind") kind: String? = null,
    ): Response<ActivityListResponse>

    @GET("api/activities/{id}/")
    suspend fun getActivity(@Path("id") id: Int): Response<ActivityDetailResponse>

    @GET("api/activities/{id}/track/")
    suspend fun getActivityTrack(@Path("id") id: Int): Response<ActivityTrackResponse>

    @POST("api/activities/{id}/delete/")
    suspend fun deleteActivity(@Path("id") id: Int): Response<Unit>

    /** Edit: crop/expand, cuts, title, kind, notes. The server keeps the old state as a version. */
    @POST("api/activities/{id}/update/")
    suspend fun updateActivity(@Path("id") id: Int, @Body body: ActivityUpdateRequest): Response<ActivityUpdateResponse>

    @GET("api/activities/{id}/share/")
    suspend fun getActivityShare(@Path("id") id: Int): Response<ActivityShareResponse>

    /** Make the public link, or change when the live one ends. */
    @POST("api/activities/{id}/share/")
    suspend fun shareActivity(@Path("id") id: Int, @Body body: ActivityShareRequest): Response<ActivityShareResponse>

    @POST("api/activities/{id}/share/revoke/")
    suspend fun unshareActivity(@Path("id") id: Int): Response<ActivityShareResponse>

    /** One photo per call, so a slow connection loses one and not the batch. */
    @Multipart
    @POST("api/activities/{id}/photos/")
    suspend fun uploadActivityPhoto(@Path("id") id: Int, @Part photo: okhttp3.MultipartBody.Part): Response<ActivityPhotosResponse>

    @POST("api/activities/photos/{photoId}/update/")
    suspend fun captionActivityPhoto(@Path("photoId") photoId: Int, @Body body: CaptionRequest): Response<ActivityPhotoResponse>

    @POST("api/activities/photos/{photoId}/delete/")
    suspend fun deleteActivityPhoto(@Path("photoId") photoId: Int): Response<Unit>

    @GET("api/activities/{id}/versions/")
    suspend fun getActivityVersions(@Path("id") id: Int): Response<ActivityVersionsResponse>

    @POST("api/activities/{id}/versions/{versionId}/restore/")
    suspend fun restoreActivityVersion(@Path("id") id: Int, @Path("versionId") versionId: Int): Response<ActivityUpdateResponse>

    /** hc_ids already on the server, so the browse list can mark rows as imported. */
    @GET("api/health/workouts/imported/")
    suspend fun getImportedWorkoutIds(
        @Query("start_date") startDate: String? = null,
        @Query("end_date") endDate: String? = null,
        @Query("all") all: Int? = null,
    ): Response<ImportedWorkoutsResponse>

    @POST("api/health/workouts/{id}/delete/")
    suspend fun deleteHealthWorkout(@Path("id") id: Int): Response<ResponseBody>

    @GET("api/health/daily/")
    suspend fun getHealthDaily(
        @Query("start_date") startDate: String? = null,
        @Query("end_date") endDate: String? = null,
        @Query("tz_offset") tzOffset: Int? = null,
    ): Response<HealthDailyResponse>

    @GET("api/health/day/{date}/")
    suspend fun getHealthDay(
        @Path("date") date: String,
        @Query("tz_offset") tzOffset: Int? = null,
    ): Response<HealthDayResponse>

    @GET("api/health/status/")
    suspend fun getHealthStatus(): Response<HealthStatusResponse>

    @POST("api/health/delete/")
    suspend fun deleteAllHealthData(): Response<ResponseBody>

    // The first call for a new account kicks the scan on the server and answers
    // "pending"; rescans themselves are web-only (CSRF-checked).
    // `only=game` trims the payload to the badge side (the full one carries every
    // map polygon); an older server ignores it and sends everything, which still parses.
    @GET("api/achievements/")
    suspend fun getAchievements(@Query("only") only: String? = "game"): Response<AchievementsResponse>

    /** Badges plus the stats sections, without map geometry. Servers from before it answer 404. */
    @GET("api/achievements/app/")
    suspend fun getAchievementsApp(): Response<AchievementsResponse>

    /** Visited places' outlines for the opening animation (IntroStore). Servers from before it answer 404. */
    @GET("api/achievements/intro/")
    suspend fun getIntroOutlines(): Response<IntroOutlinesResponse>

    // --- Family Circle (mutual location sharing + place enter/exit alerts) ---

    @GET("api/family/circles/")
    suspend fun getFamilyCircles(): Response<FamilyCirclesListResponse>

    @POST("api/family/circles/")
    suspend fun createFamilyCircle(@Body body: FamilyCircleCreateRequest): Response<FamilyCircleDetailResponse>

    @GET("api/family/circles/{id}/")
    suspend fun getFamilyCircle(@Path("id") circleId: Int): Response<FamilyCircleDetailResponse>

    @POST("api/family/circles/{id}/rename/")
    suspend fun renameFamilyCircle(@Path("id") circleId: Int, @Body body: FamilyCircleRenameRequest): Response<ResponseBody>

    @POST("api/family/circles/{id}/delete/")
    suspend fun deleteFamilyCircle(@Path("id") circleId: Int): Response<ResponseBody>

    /** Mint (or, with `rotate=true`, replace) the circle's join link. Any accepted member may call this. */
    @POST("api/family/circles/{id}/invite/")
    suspend fun inviteFamilyCircle(@Path("id") circleId: Int, @Body body: FamilyCircleInviteRequest): Response<FamilyCircleInviteResponse>

    @POST("api/family/circles/{id}/leave/")
    suspend fun leaveFamilyCircle(@Path("id") circleId: Int): Response<ResponseBody>

    @POST("api/family/circles/{circleId}/members/{userId}/remove/")
    suspend fun removeFamilyMember(@Path("circleId") circleId: Int, @Path("userId") userId: Int): Response<ResponseBody>

    /** The caller's own live-location-sharing toggle for one circle. Autosave. */
    @POST("api/family/share/")
    suspend fun setFamilyShareLocation(@Body body: FamilyShareRequest): Response<FamilyShareResponse>

    @GET("api/family/circles/{id}/places/")
    suspend fun getFamilyPlaces(@Path("id") circleId: Int): Response<FamilyPlacesResponse>

    /** Self-serve: any accepted circle member may create a shared place. */
    @POST("api/family/circles/{id}/places/")
    suspend fun createFamilyPlace(@Path("id") circleId: Int, @Body body: FamilyPlaceCreateRequest): Response<FamilyPlaceItem>

    @POST("api/family/places/{id}/update/")
    suspend fun updateFamilyPlace(@Path("id") placeId: Int, @Body body: FamilyPlaceUpdateRequest): Response<FamilyPlaceItem>

    @POST("api/family/places/{id}/delete/")
    suspend fun deleteFamilyPlace(@Path("id") placeId: Int): Response<ResponseBody>

    /** The caller's own enter/exit subscription for one place — opt-out, not
     *  opt-in (see tracker/family_tasks.py). GET reports effective settings even
     *  before the member has ever visited this screen. */
    @GET("api/family/places/{id}/alerts/")
    suspend fun getFamilyPlaceAlerts(@Path("id") placeId: Int): Response<FamilyPlaceAlertResponse>

    @POST("api/family/places/{id}/alerts/")
    suspend fun setFamilyPlaceAlerts(@Path("id") placeId: Int, @Body body: FamilyPlaceAlertRequest): Response<FamilyPlaceAlertResponse>

    /** Latest fix (+ a short recent trail) per accepted, sharing member of one circle. */
    @GET("api/family/circles/{id}/locations/")
    suspend fun getFamilyLocations(@Path("id") circleId: Int): Response<FamilyLocationsResponse>

    @POST("api/family/push-token/")
    suspend fun registerFamilyPushToken(@Body body: FamilyPushTokenRequest): Response<ResponseBody>

    @POST("api/family/push-token/unregister/")
    suspend fun unregisterFamilyPushToken(@Body body: FamilyPushTokenUnregisterRequest): Response<ResponseBody>

    // --- Flights ---

    @GET("api/flights/")
    suspend fun getFlights(): Response<FlightsResponse>

    /** Body is the flight's fields (see views._apply_flight); a 409 carries
     *  `existing_id` when that flight is already logged. */
    @POST("api/flights/")
    suspend fun createFlight(@Body body: Map<String, @JvmSuppressWildcards Any>): Response<FlightResponse>

    @POST("api/flights/{id}/update/")
    suspend fun updateFlight(@Path("id") id: Int, @Body body: Map<String, @JvmSuppressWildcards Any>): Response<FlightResponse>

    @POST("api/flights/{id}/delete/")
    suspend fun deleteFlight(@Path("id") id: Int, @Body body: Map<String, String> = emptyMap()): Response<ResponseBody>

    @GET("api/flights/lookup/")
    suspend fun lookupFlight(@Query("number") number: String, @Query("date") date: String): Response<FlightLookupResponse>

    @GET("api/flights/tracks/")
    suspend fun getFlightTracks(): Response<FlightTracksResponse>

    /** Re-run track matching for one flight (overrides an earlier unlink). */
    @POST("api/flights/{id}/track/")
    suspend fun matchFlightTrack(@Path("id") id: Int, @Body body: Map<String, String> = emptyMap()): Response<FlightResponse>

    @POST("api/flights/{id}/track/unlink/")
    suspend fun unlinkFlightTrack(@Path("id") id: Int, @Body body: Map<String, String> = emptyMap()): Response<FlightResponse>

    @GET("api/flights/{id}/track/points/")
    suspend fun getFlightTrackPoints(@Path("id") id: Int): Response<FlightTrackPointsResponse>

    /** Fetch the flight's track from OpenSky now. */
    @POST("api/flights/{id}/opensky/")
    suspend fun fetchFlightOpenSky(@Path("id") id: Int, @Body body: Map<String, String> = emptyMap()): Response<FlightResponse>

    /** Upload a KML (e.g. from Flightradar24): it becomes the flight's recorded track. */
    @Multipart
    @POST("api/flights/{id}/kml/")
    suspend fun uploadFlightKml(@Path("id") id: Int, @Part file: okhttp3.MultipartBody.Part): Response<FlightKmlResponse>

    /** Preview a track for the (unsaved) form: action "match" or "opensky". */
    @POST("api/flights/track/preview/")
    suspend fun previewFlightTrack(@Body body: Map<String, @JvmSuppressWildcards Any>): Response<FlightTrackPreview>

    /** Parse a KML/KMZ/CSV for the form without storing it. */
    @Multipart
    @POST("api/flights/track/preview-file/")
    suspend fun previewFlightTrackFile(
        @Part file: okhttp3.MultipartBody.Part,
        @Part flight: okhttp3.MultipartBody.Part? = null,
    ): Response<FlightTrackPreview>

    /** Match every flight with no track yet. */
    @POST("api/flights/tracks/match/")
    suspend fun matchAllFlightTracks(@Body body: Map<String, String> = emptyMap()): Response<FlightMatchResponse>

    @Multipart
    @POST("api/flights/{id}/pass/")
    suspend fun uploadBoardingPass(@Path("id") id: Int, @Part image: okhttp3.MultipartBody.Part): Response<FlightResponse>

    // --- Trip blog (tracker/trip_blog_views.py) ---

    @GET("api/tripblog/featured/")
    suspend fun getFeaturedTrip(): Response<TripFeaturedResponse>

    @GET("api/tripblog/{id}/status/")
    suspend fun getTripStatus(@Path("id") id: Int): Response<TripStatus>

    @GET("api/tripblog/{id}/feed/")
    suspend fun getTripFeed(@Path("id") id: Int, @Query("before") before: String?): Response<TripFeed>

    @GET("api/tripblog/{id}/comments/{post}/")
    suspend fun getTripBlogComments(@Path("id") id: Int, @Path("post") postId: Int): Response<TripCommentsResponse>

    @POST("api/tripblog/{id}/comment/")
    suspend fun postTripComment(@Path("id") id: Int, @Body body: Map<String, @JvmSuppressWildcards Any>): Response<TripCommentResponse>

    @POST("api/tripblog/{id}/comment/{cid}/delete/")
    suspend fun deleteTripComment(@Path("id") id: Int, @Path("cid") commentId: Int, @Body body: Map<String, String> = emptyMap()): Response<ResponseBody>

    @POST("api/tripblog/{id}/react/")
    suspend fun reactTripPost(@Path("id") id: Int, @Body body: Map<String, @JvmSuppressWildcards Any>): Response<TripReactResponse>

    /** Create a post or a draft (publish=false). Idempotent on client_id. */
    @POST("api/tripblog/{id}/posts/")
    suspend fun createTripPost(@Path("id") id: Int, @Body body: Map<String, @JvmSuppressWildcards Any>): Response<TripPostDto>

    @POST("api/tripblog/{id}/posts/{post}/")
    suspend fun updateTripPost(@Path("id") id: Int, @Path("post") postId: Int, @Body body: Map<String, @JvmSuppressWildcards Any>): Response<TripPostDto>

    @POST("api/tripblog/{id}/posts/{post}/delete/")
    suspend fun deleteTripPost(@Path("id") id: Int, @Path("post") postId: Int, @Body body: Map<String, String> = emptyMap()): Response<ResponseBody>

    @Multipart
    @POST("api/tripblog/{id}/posts/{post}/photo/")
    suspend fun uploadTripPhoto(
        @Path("id") id: Int,
        @Path("post") postId: Int,
        @Part file: okhttp3.MultipartBody.Part,
        @Part("order") order: okhttp3.RequestBody,
    ): Response<ResponseBody>

    /** One chunk of a video; see trip_post_video_api for the resume protocol. */
    @Multipart
    @POST("api/tripblog/{id}/posts/{post}/video/")
    suspend fun uploadTripVideoChunk(
        @Path("id") id: Int,
        @Path("post") postId: Int,
        @Part chunk: okhttp3.MultipartBody.Part,
        @Part("index") index: okhttp3.RequestBody,
        @Part("total") total: okhttp3.RequestBody,
        @Part("name") name: okhttp3.RequestBody,
        @Part("order") order: okhttp3.RequestBody,
        @Part("media_id") mediaId: okhttp3.RequestBody?,
    ): Response<TripChunkResponse>

    @GET("api/tripblog/{id}/my-location/")
    suspend fun getTripMyLocation(@Path("id") id: Int): Response<TripMyLocationResponse>
}
