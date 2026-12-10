package com.roamly.net

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.core.content.ContextCompat
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import java.net.Inet4Address
import java.net.Inet6Address
import java.net.InetAddress

/**
 * Android 17's local network permission, for a self-hosted server on the
 * user's own network.
 *
 * From targetSdk 37, Android blocks every connection to a local-network
 * address unless the app holds ACCESS_LOCAL_NETWORK, and a blocked TCP
 * connection just times out — there is no error that says why. A server at
 * 192.168.x.x or `roamly.local` would look as if it had gone offline. So the
 * permission is asked for before the first request to such a server (sign-in,
 * or the first launch after this update), and the You tab and the upload
 * worker say plainly when it is off.
 *
 * Below Android 17 the permission does not exist and [granted] is always true.
 */
object LocalNetwork {
    const val PERMISSION = Manifest.permission.ACCESS_LOCAL_NETWORK

    /** The platform enforces the permission on this device. */
    fun applies(): Boolean = Build.VERSION.SDK_INT >= 37

    fun granted(context: Context): Boolean =
        !applies() || ContextCompat.checkSelfPermission(context, PERMISSION) == PackageManager.PERMISSION_GRANTED

    /**
     * True when this phone would block [serverUrl] for want of the permission:
     * Android 17+, not granted, and the server is on the local network.
     */
    suspend fun blocks(context: Context, serverUrl: String?): Boolean =
        applies() && !granted(context) && !serverUrl.isNullOrBlank() && isLocalServer(serverUrl)

    /**
     * Whether [serverUrl] points at the local network: by name first (a private
     * IP literal, `.local`, `.lan`, `.home.arpa`), then by what the name
     * resolves to, which catches a public-looking name that a home router's DNS
     * answers with a LAN address. A lookup that fails or hangs counts as not
     * local: the name check already covers the usual home setups.
     */
    suspend fun isLocalServer(serverUrl: String): Boolean {
        val host = serverUrl.trim().toHttpUrlOrNull()?.host ?: return false
        if (isLocalName(host)) return true
        return withContext(Dispatchers.IO) {
            withTimeoutOrNull(3_000) {
                runCatching { InetAddress.getAllByName(host).any(::isLocalAddress) }.getOrDefault(false)
            } ?: false
        }
    }

    /** A host name or IP literal that is on the local network without a lookup. */
    fun isLocalName(host: String): Boolean {
        val h = host.lowercase().trim('[', ']')
        if (h.endsWith(".local") || h.endsWith(".lan") || h.endsWith(".home.arpa")) return true
        val v4 = h.split('.').takeIf { it.size == 4 }?.map { it.toIntOrNull() ?: return false }
        if (v4 != null) {
            if (v4.any { it !in 0..255 }) return false
            return isLocalV4(v4[0], v4[1])
        }
        if (':' in h) return h.startsWith("fc") || h.startsWith("fd") || h.startsWith("fe80")
        return false
    }

    /**
     * Private (RFC 1918), link-local and CGNAT (100.64/10, which Tailscale uses)
     * IPv4, and unique-local or link-local IPv6. Loopback is left out: it never
     * leaves the phone, and the permission covers traffic that does.
     */
    fun isLocalAddress(addr: InetAddress): Boolean = when (addr) {
        is Inet4Address -> addr.address.let { b -> isLocalV4(b[0].toInt() and 0xff, b[1].toInt() and 0xff) }
        is Inet6Address -> addr.isLinkLocalAddress || (addr.address[0].toInt() and 0xfe) == 0xfc
        else -> false
    }

    private fun isLocalV4(a: Int, b: Int): Boolean =
        a == 10 || (a == 172 && b in 16..31) || (a == 192 && b == 168) || (a == 169 && b == 254) ||
            (a == 100 && b in 64..127)

    /** Roamly's app-info page, where Nearby devices (which holds local network access) is switched on. */
    fun openSettings(context: Context) {
        runCatching {
            context.startActivity(
                Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.fromParts("package", context.packageName, null))
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            )
        }
    }
}
