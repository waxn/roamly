package com.roamly.ui.auth

/** What the login screen makes of the typed server address. */
sealed interface ServerAddress {
    /** Fine as typed (trimmed, no trailing slash). */
    data class Ok(val url: String) : ServerAddress
    /** Plain http to a host that is not on this network: the password would cross the internet unencrypted. */
    data class Insecure(val url: String) : ServerAddress
    data class Invalid(val message: String) : ServerAddress

    companion object {
        /**
         * Check a typed address. A scheme is required (OkHttp throws without one,
         * and guessing https for an http-only home server fails confusingly).
         * http is accepted silently for addresses that are clearly local — the
         * emulator host, localhost, private IPv4 ranges, `.local`/`.lan` names —
         * and needs confirmation otherwise.
         */
        fun parse(raw: String): ServerAddress {
            val url = raw.trim().trimEnd('/')
            val scheme = url.substringBefore("://", missingDelimiterValue = "").lowercase()
            if (scheme.isEmpty()) return Invalid("Enter the full address, starting with https:// (or http:// on your own network).")
            if (scheme != "http" && scheme != "https") return Invalid("The address must start with https:// or http://.")
            val host = url.substringAfter("://").substringBefore('/').substringBefore('?')
                .let { if (it.startsWith("[")) it.substringBefore(']') + "]" else it.substringBefore(':') }
                .substringAfter('@').lowercase()
            if (host.isBlank()) return Invalid("The address has no server name.")
            return if (scheme == "http" && !isLocal(host)) Insecure(url) else Ok(url)
        }

        internal fun isLocal(host: String): Boolean {
            if (host == "localhost" || host.endsWith(".local") || host.endsWith(".lan") || host.endsWith(".home.arpa")) return true
            if (host.startsWith("[")) return host == "[::1]" || host.startsWith("[fd") || host.startsWith("[fe80")
            val parts = host.split('.').map { it.toIntOrNull() ?: return false }
            if (parts.size != 4 || parts.any { it !in 0..255 }) return false
            val (a, b) = parts
            return a == 10 || a == 127 || (a == 192 && b == 168) || (a == 172 && b in 16..31) || (a == 169 && b == 254) ||
                (a == 100 && b in 64..127)  // CGNAT, which Tailscale uses
        }
    }
}
