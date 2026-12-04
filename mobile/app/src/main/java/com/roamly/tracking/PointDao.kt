package com.roamly.tracking

import androidx.room3.*
import kotlinx.coroutines.flow.Flow

@Dao
interface PointDao {
    @Insert(onConflict = OnConflictStrategy.IGNORE)
    suspend fun insert(point: CachedPoint): Long

    @Insert(onConflict = OnConflictStrategy.IGNORE)
    suspend fun insertAll(points: List<CachedPoint>)

    @Query("UPDATE cached_points SET synced = 1 WHERE id IN (:ids)")
    suspend fun markSynced(ids: List<Long>)

    /**
     * Set aside points the server refused. The value 2 is neither waiting (0)
     * nor delivered (1), so they are not retried and never pruned.
     */
    @Query("UPDATE cached_points SET synced = 2 WHERE id IN (:ids)")
    suspend fun quarantine(ids: List<Long>)

    @Query("SELECT * FROM cached_points WHERE synced = 0 ORDER BY timestamp ASC LIMIT :limit")
    suspend fun getUnsynced(limit: Int = 500): List<CachedPoint>

    @Query("SELECT COUNT(*) FROM cached_points WHERE synced = 0")
    fun unsyncedCountFlow(): Flow<Int>

    @Query("SELECT COUNT(*) FROM cached_points WHERE synced = 0")
    suspend fun unsyncedCount(): Int

    @Query("SELECT COUNT(*) FROM cached_points")
    fun totalCountFlow(): Flow<Int>

    @Query("DELETE FROM cached_points WHERE synced != 0 AND timestamp < :cutoffMs")
    suspend fun pruneOldSynced(cutoffMs: Long)

    @Query("DELETE FROM cached_points")
    suspend fun deleteAll()
}
