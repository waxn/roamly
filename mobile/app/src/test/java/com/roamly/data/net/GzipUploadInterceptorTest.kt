package com.roamly.data.net

import okhttp3.Call
import okhttp3.Connection
import okhttp3.Interceptor
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import okio.Buffer
import okio.GzipSource
import okio.buffer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.TimeUnit

class GzipUploadInterceptorTest {

    private val json = "application/json".toMediaType()
    private val bigJson = "[" + (1..200).joinToString(",") { """{"lat":1.5,"lon":2.5,"ts":$it}""" } + "]"

    /** Answers each request with the next queued (code, advertises) pair and records what it was sent. */
    private class FakeChain(
        private val request: Request,
        private val answers: ArrayDeque<Pair<Int, Boolean>>,
    ) : Interceptor.Chain {
        val sent = mutableListOf<Request>()

        override fun request() = request
        override fun proceed(request: Request): Response {
            sent += request
            val (code, advertises) = answers.removeFirst()
            return Response.Builder()
                .request(request)
                .protocol(Protocol.HTTP_1_1)
                .code(code)
                .message("x")
                .apply { if (advertises) header(GzipUploadInterceptor.ADVERTISE_HEADER, "gzip") }
                .body("{}".toResponseBody())
                .build()
        }
        override fun connection(): Connection? = null
        override fun call(): Call = throw UnsupportedOperationException()
        override fun connectTimeoutMillis() = 0
        override fun withConnectTimeout(timeout: Int, unit: TimeUnit) = this
        override fun readTimeoutMillis() = 0
        override fun withReadTimeout(timeout: Int, unit: TimeUnit) = this
        override fun writeTimeoutMillis() = 0
        override fun withWriteTimeout(timeout: Int, unit: TimeUnit) = this
    }

    private fun post(path: String, body: String) = Request.Builder()
        .url("https://example.test$path")
        .post(body.toRequestBody(json))
        .build()

    private fun run(i: GzipUploadInterceptor, req: Request, vararg answers: Pair<Int, Boolean>): Pair<Response, FakeChain> {
        val chain = FakeChain(req, ArrayDeque(answers.toList()))
        return i.intercept(chain) to chain
    }

    private fun bodyText(r: Request): String {
        val buf = Buffer().also { r.body!!.writeTo(it) }
        return if (r.header("Content-Encoding") == "gzip") GzipSource(buf).buffer().readUtf8() else buf.readUtf8()
    }

    @Test fun firstUploadGoesPlainThenTheServerIsLearned() {
        val i = GzipUploadInterceptor()
        val (_, chain) = run(i, post("/api/push/batch/", bigJson), 200 to true)
        assertNull(chain.sent.single().header("Content-Encoding"))
        assertEquals("https://example.test:443", i.gzipOrigin)
    }

    @Test fun aLearnedServerGetsACompressedBodyThatRoundTrips() {
        val i = GzipUploadInterceptor().apply { gzipOrigin = "https://example.test:443" }
        val (_, chain) = run(i, post("/api/push/batch/", bigJson), 200 to true)
        val sent = chain.sent.single()
        assertEquals("gzip", sent.header("Content-Encoding"))
        assertTrue(sent.body!!.contentLength() in 1 until bigJson.length)
        assertEquals(bigJson, bodyText(sent))
    }

    @Test fun cellUploadsAreCompressedToo() {
        val i = GzipUploadInterceptor().apply { gzipOrigin = "https://example.test:443" }
        val (_, chain) = run(i, post("/api/cells/push/", bigJson), 200 to true)
        assertEquals("gzip", chain.sent.single().header("Content-Encoding"))
    }

    @Test fun smallBodiesAndOtherPathsStayPlain() {
        val i = GzipUploadInterceptor().apply { gzipOrigin = "https://example.test:443" }
        assertNull(run(i, post("/api/push/batch/", "[]"), 200 to true).second.sent.single().header("Content-Encoding"))
        assertNull(run(i, post("/api/journals/save/", bigJson), 200 to true).second.sent.single().header("Content-Encoding"))
    }

    @Test fun anotherOriginIsNotCompressed() {
        val i = GzipUploadInterceptor().apply { gzipOrigin = "https://other.test:443" }
        assertNull(run(i, post("/api/push/batch/", bigJson), 200 to false).second.sent.single().header("Content-Encoding"))
    }

    @Test fun aServerThatNoLongerTakesGzipNeverSeesItAsARejection() {
        // An older server reads gzip as broken JSON and answers 400 without the header:
        // the request is resent plain and the uploader only ever sees that answer.
        val i = GzipUploadInterceptor().apply { gzipOrigin = "https://example.test:443" }
        val (response, chain) = run(i, post("/api/push/batch/", bigJson), 400 to false, 200 to false)
        assertEquals(2, chain.sent.size)
        assertEquals("gzip", chain.sent[0].header("Content-Encoding"))
        assertNull(chain.sent[1].header("Content-Encoding"))
        assertEquals(bigJson, bodyText(chain.sent[1]))
        assertEquals(200, response.code)
        assertNull(i.gzipOrigin)
    }

    @Test fun aGenuineRejectionPassesThroughOnce() {
        val i = GzipUploadInterceptor().apply { gzipOrigin = "https://example.test:443" }
        val (response, chain) = run(i, post("/api/push/batch/", bigJson), 400 to true)
        assertEquals(1, chain.sent.size)
        assertEquals(400, response.code)
        assertEquals("https://example.test:443", i.gzipOrigin)
    }
}
