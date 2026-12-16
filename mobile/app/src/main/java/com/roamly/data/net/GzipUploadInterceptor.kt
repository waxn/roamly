package com.roamly.data.net

import okhttp3.HttpUrl
import okhttp3.Interceptor
import okhttp3.RequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okio.Buffer
import okio.GzipSink
import okio.buffer
import javax.inject.Inject
import javax.inject.Singleton

/**
 * Gzips the two upload bodies (point batches and cell samples) for a server that
 * says it accepts compressed requests.
 *
 * Each upload wakes the cellular radio, and a smaller body gets it back to idle
 * sooner. Point JSON is highly repetitive and shrinks several times over.
 *
 * **Only for a server that has said so.** A Roamly server that understands gzip
 * uploads (`GzipRequestMiddleware`) sends [ADVERTISE_HEADER] on every `/api/`
 * response; this remembers the origin it last saw it from and compresses only for
 * that origin. An older server would read the gzip bytes as broken JSON and answer
 * HTTP 400 with an `error`, which [com.roamly.data.api.isPointRejection] takes as
 * the server rejecting the points themselves, setting them aside for good. So the
 * first upload after a process start always goes plain, and a compressed request
 * whose 400/415 answer lacks the header (the server was downgraded, or another
 * server now answers at that address) is forgotten and resent plain before the
 * uploader ever sees it. A 400 that does carry the header is a genuine rejection
 * and passes through unchanged.
 *
 * The compressed body has a fixed length on purpose: Django reads a body by its
 * Content-Length, and a chunked one would arrive empty.
 */
@Singleton
class GzipUploadInterceptor @Inject constructor() : Interceptor {

    /** scheme://host:port of the server that last advertised gzip uploads, if any. */
    @Volatile
    internal var gzipOrigin: String? = null

    override fun intercept(chain: Interceptor.Chain): Response {
        val request = chain.request()
        val origin = originOf(request.url)
        val body = request.body
        val compress = body != null &&
            origin == gzipOrigin &&
            request.method == "POST" &&
            request.header("Content-Encoding") == null &&
            isUpload(request.url.encodedPath) &&
            body.contentLength() >= MIN_BYTES
        if (!compress) return learn(chain.proceed(request), origin)

        val zipped = request.newBuilder()
            .header("Content-Encoding", "gzip")
            .method(request.method, gzip(body!!))
            .build()
        val response = chain.proceed(zipped)
        if ((response.code == 400 || response.code == 415) && !advertises(response)) {
            gzipOrigin = null
            response.close()
            return learn(chain.proceed(request), origin)
        }
        return learn(response, origin)
    }

    private fun learn(response: Response, origin: String): Response {
        if (advertises(response)) {
            gzipOrigin = origin
        } else if (gzipOrigin == origin && "/api/" in response.request.url.encodedPath) {
            // An /api/ answer without it: a proxy's error page, or a server that no
            // longer takes gzip. Go plain until the header is seen again.
            gzipOrigin = null
        }
        return response
    }

    companion object {
        const val ADVERTISE_HEADER = "X-Roamly-Request-Encoding"

        /** Below this a compressed body saves nothing worth the CPU. */
        internal const val MIN_BYTES = 1024L

        private val UPLOAD_PATHS = listOf("/api/push/batch/", "/api/cells/push/")

        internal fun isUpload(encodedPath: String): Boolean =
            UPLOAD_PATHS.any { encodedPath.endsWith(it) }

        internal fun originOf(url: HttpUrl): String = "${url.scheme}://${url.host}:${url.port}"

        private fun advertises(response: Response): Boolean =
            response.header(ADVERTISE_HEADER)?.trim()?.equals("gzip", ignoreCase = true) == true

        internal fun gzip(body: RequestBody): RequestBody {
            val out = Buffer()
            GzipSink(out).buffer().use { body.writeTo(it) }
            return out.readByteString().toRequestBody(body.contentType())
        }
    }
}
