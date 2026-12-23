package com.roamly.data.repository

import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInfo
import android.content.pm.PackageInstaller
import android.content.pm.PackageManager
import android.content.pm.Signature
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.core.content.FileProvider
import androidx.core.content.pm.PackageInfoCompat
import com.roamly.data.api.RoamlyApi
import com.roamly.data.api.VersionInfo
import com.roamly.receiver.InstallResultReceiver
import dagger.hilt.android.qualifiers.ApplicationContext
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import java.io.File
import java.security.MessageDigest
import javax.inject.Inject
import javax.inject.Singleton

/** Outcome of an update check. */
sealed class UpdateCheck {
    /** A newer build is available on the server. */
    data class Available(val info: VersionInfo, val currentVersion: String) : UpdateCheck()
    /** Already on the latest (or newer) build. */
    object UpToDate : UpdateCheck()
    /** Check failed (offline, server/GitHub error). Handled quietly. */
    object Failed : UpdateCheck()
}

/**
 * In-app updater. The Android app is sideloaded (no Play Store); the server
 * proxies the latest signed APK from its GitHub release. This checks the
 * server's [RoamlyApi.getLatestVersion], downloads the APK via
 * [RoamlyApi.downloadApk], and hands it to the system package installer.
 *
 * Android can't silently install for a non-system app: the OS always shows its
 * install-confirmation screen and first requires "install unknown apps" for us.
 */
@Singleton
class UpdateRepository @Inject constructor(
    private val api: RoamlyApi,
    @ApplicationContext private val context: Context,
) {

    /** Installed app versionName, e.g. "1.11.0". */
    fun currentVersionName(): String = try {
        context.packageManager.getPackageInfo(context.packageName, 0).versionName ?: ""
    } catch (e: Exception) {
        ""
    }

    /** Ask the server for the latest build ([testBuilds]: test builds too) and
     *  compare against what's installed. */
    suspend fun checkForUpdate(testBuilds: Boolean): UpdateCheck = try {
        val resp = api.getLatestVersion(test = if (testBuilds) 1 else null)
        val body = resp.body()
        if (!resp.isSuccessful || body == null || body.versionName.isBlank()) {
            UpdateCheck.Failed
        } else {
            val current = currentVersionName()
            if (isNewerVersion(body.versionName, current)) {
                UpdateCheck.Available(body, current)
            } else {
                UpdateCheck.UpToDate
            }
        }
    } catch (e: Exception) {
        UpdateCheck.Failed
    }

    /**
     * Download the APK into cacheDir/updates/, reporting 0..100 progress.
     * [testBuilds] must be what the check that found [info] used.
     * Returns the downloaded file, or null on failure.
     */
    suspend fun downloadApk(info: VersionInfo, testBuilds: Boolean, onProgress: (Int) -> Unit): File? = withContext(Dispatchers.IO) {
        try {
            val resp = api.downloadApk(test = if (testBuilds) 1 else null)
            val body = resp.body()
            if (!resp.isSuccessful || body == null) return@withContext null

            val dir = File(context.cacheDir, "updates").apply { mkdirs() }
            // Clear stale downloads so we never install an old cached APK.
            dir.listFiles()?.forEach { it.delete() }
            val outFile = File(dir, "Roamly${info.versionName}.apk")

            val total = if (info.size > 0) info.size else body.contentLength()
            body.byteStream().use { input ->
                outFile.outputStream().use { output ->
                    val buf = ByteArray(64 * 1024)
                    var read: Int
                    var downloaded = 0L
                    var lastPct = -1
                    while (input.read(buf).also { read = it } != -1) {
                        output.write(buf, 0, read)
                        downloaded += read
                        if (total > 0) {
                            val pct = ((downloaded * 100) / total).toInt().coerceIn(0, 100)
                            if (pct != lastPct) {
                                lastPct = pct
                                onProgress(pct)
                            }
                        }
                    }
                }
            }
            onProgress(100)
            outFile
        } catch (e: Exception) {
            null
        }
    }

    /**
     * True if the app may install packages. On Android O+ the user must have
     * granted "install unknown apps"; below O it's implied by the permission.
     */
    fun canInstall(): Boolean =
        Build.VERSION.SDK_INT < Build.VERSION_CODES.O ||
            context.packageManager.canRequestPackageInstalls()

    /** Send the user to the system "install unknown apps" screen for this app. False if no screen answers. */
    fun openUnknownSourcesSettings(): Boolean {
        val intent = Intent(
            Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
            Uri.parse("package:${context.packageName}"),
        ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        return runCatching { context.startActivity(intent) }.isSuccess
    }

    /**
     * True only if [file] is a genuine newer build of this app: same package
     * name, a higher versionCode, and signed by exactly the certificate(s) the
     * installed app is signed with.
     *
     * The APK comes from whatever server the user configured (proxying GitHub),
     * possibly over plain HTTP, and the "Update available" banner is a trusted
     * prompt. Android's own signature check only protects *this* package: an
     * APK with a different package name installs as a brand-new app through
     * that same prompt. So nothing is handed to the installer unless it is
     * provably ours.
     */
    suspend fun verifyApk(file: File): Boolean = withContext(Dispatchers.IO) {
        try {
            val pm = context.packageManager
            @Suppress("DEPRECATION")
            val flags = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                PackageManager.GET_SIGNING_CERTIFICATES
            } else {
                PackageManager.GET_SIGNATURES
            }
            @Suppress("DEPRECATION")
            val archive = pm.getPackageArchiveInfo(file.path, flags) ?: return@withContext false
            if (archive.packageName != context.packageName) return@withContext false
            @Suppress("DEPRECATION")
            val installed = pm.getPackageInfo(context.packageName, flags)
            if (PackageInfoCompat.getLongVersionCode(archive) <=
                PackageInfoCompat.getLongVersionCode(installed)
            ) return@withContext false
            val archiveCerts = signerDigests(archive)
            archiveCerts.isNotEmpty() && archiveCerts == signerDigests(installed)
        } catch (e: Exception) {
            false
        }
    }

    /** SHA-256 of each current signing certificate (no rotation history). */
    private fun signerDigests(info: PackageInfo): Set<String> {
        val sigs: Array<Signature> = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            info.signingInfo?.apkContentsSigners ?: emptyArray()
        } else {
            @Suppress("DEPRECATION")
            info.signatures ?: emptyArray()
        }
        return sigs.map { sig ->
            MessageDigest.getInstance("SHA-256").digest(sig.toByteArray())
                .joinToString("") { "%02x".format(it) }
        }.toSet()
    }

    /**
     * Hand a downloaded APK to the system installer through a [PackageInstaller]
     * session. On Android 12+ the session asks for [USER_ACTION_NOT_REQUIRED], so
     * once Roamly is the installer of record the OS can apply later updates
     * without the confirmation screen (it still shows one when it can't, which the
     * result receiver launches). Falls back to the plain VIEW intent if the
     * session can't be created. Copies the whole APK, so it runs on the IO
     * dispatcher. False when neither path could even start; the session's own
     * outcome arrives later at [InstallResultReceiver].
     */
    suspend fun install(file: File): Boolean = withContext(Dispatchers.IO) {
        try {
            val installer = context.packageManager.packageInstaller
            val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL).apply {
                setAppPackageName(context.packageName)
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                    setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED)
                }
            }
            val id = installer.createSession(params)
            installer.openSession(id).use { session ->
                file.inputStream().use { input ->
                    session.openWrite("roamly.apk", 0, file.length()).use { out ->
                        input.copyTo(out)
                        session.fsync(out)
                    }
                }
                val callback = Intent(context, InstallResultReceiver::class.java)
                // Must be mutable: the system fills in the status and confirm intent.
                val pending = PendingIntent.getBroadcast(
                    context, id, callback,
                    PendingIntent.FLAG_UPDATE_CURRENT or
                        (if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) PendingIntent.FLAG_MUTABLE else 0),
                )
                session.commit(pending.intentSender)
            }
            true
        } catch (e: Exception) {
            installViaIntent(file)
        }
    }

    /** Plain system installer screen — the fallback path. False if nothing can open it. */
    private fun installViaIntent(file: File): Boolean = runCatching {
        val uri = FileProvider.getUriForFile(context, "${context.packageName}.fileprovider", file)
        val intent = Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(uri, "application/vnd.android.package-archive")
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        context.startActivity(intent)
    }.isSuccess
}

/**
 * Is [remote] a higher version than [local]? Numbers compare part by part, and a
 * test build ("1.55.0-rc2") comes after earlier test builds of the same version
 * and before the finished "1.55.0", so a phone on a test build is offered both
 * the next one and the final release.
 */
internal fun isNewerVersion(remote: String, local: String): Boolean {
    val (r, rRc) = parseVersion(remote)
    val (l, lRc) = parseVersion(local)
    for (i in 0 until maxOf(r.size, l.size)) {
        val rv = r.getOrElse(i) { 0 }
        val lv = l.getOrElse(i) { 0 }
        if (rv != lv) return rv > lv
    }
    return rRc > lRc
}

/** The numeric parts, and the test build number (a finished release counts as the last one). */
private fun parseVersion(v: String): Pair<List<Int>, Int> {
    val name = v.trim().removePrefix("v")
    val numbers = name.substringBefore('-').split('.')
        .map { part -> part.takeWhile { it.isDigit() }.toIntOrNull() ?: 0 }
    val rc = if ('-' in name) name.substringAfter('-').filter { it.isDigit() }.toIntOrNull() ?: 0 else Int.MAX_VALUE
    return numbers to rc
}
