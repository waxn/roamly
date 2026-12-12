package com.roamly.data.repository

import com.roamly.data.api.AchievementsResponse
import com.roamly.data.api.RoamlyApi
import javax.inject.Inject
import javax.inject.Singleton

@Singleton
class AchievementsRepository @Inject constructor(
    private val api: RoamlyApi,
) {
    /**
     * Badges plus the stats sections (`/api/achievements/app/`), or just the
     * badges (`?only=game`) when the server is older than the sections endpoint
     * and answers 404. Not remembered: the next account may be on a newer server.
     */
    suspend fun load(): Result<AchievementsResponse> {
        val r = runCatching { api.getAchievementsApp() }.getOrNull()
        if (r != null && r.code() == 404) return safeApiCall { api.getAchievements() }
        return safeApiCall { r ?: api.getAchievementsApp() }
    }
}
