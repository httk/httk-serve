import com.sun.net.httpserver.HttpsConfigurator;
import com.sun.net.httpserver.HttpsServer;
import java.net.InetSocketAddress;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.KeyStore;
import java.time.Duration;
import java.util.HashMap;
import java.util.Properties;
import javax.net.ssl.KeyManagerFactory;
import javax.net.ssl.SSLContext;
import org.eclipse.dataspacetck.core.system.ConsoleMonitor;
import org.eclipse.dataspacetck.runtime.TckRuntime;
import org.junit.platform.engine.FilterResult;

/** Run unchanged Eclipse tests selected by the reviewed scenario manifest of an httk.serve.dsp provider. */
public class DspTck {
    public static void main(String[] args) throws Exception {
        var directory = Path.of(args[0]);
        var properties = new Properties();
        try (var reader = Files.newBufferedReader(directory.resolve("tck.properties"))) {
            properties.load(reader);
        }
        var config = new HashMap<String, String>();
        properties.forEach((key, value) -> config.put(key.toString(), value.toString()));
        config.put("dataspacetck.launcher", "org.eclipse.dataspacetck.dsp.system.DspSystemLauncher");
        var scenarios = Files.readAllLines(Path.of(args[1])).stream()
                .map(String::strip).filter(line -> !line.isEmpty() && !line.startsWith("#")).toList();
        if (scenarios.isEmpty() || scenarios.stream().distinct().count() != scenarios.size()) {
            throw new IllegalArgumentException("Empty or duplicate scenario selection");
        }

        // TLS termination for Eclipse's HTTP-only callback listener, on the same host.
        var keys = KeyStore.getInstance("PKCS12");
        try (var input = Files.newInputStream(directory.resolve("tls.p12"))) {
            keys.load(input, "changeit".toCharArray());
        }
        var managers = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm());
        managers.init(keys, "changeit".toCharArray());
        var tls = SSLContext.getInstance("TLS");
        tls.init(managers.getKeyManagers(), null, null);
        var callbacks = HttpsServer.create(new InetSocketAddress("127.0.0.1", 8443), 0);
        callbacks.setHttpsConfigurator(new HttpsConfigurator(tls));
        var client = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(5)).build();
        callbacks.createContext("/", exchange -> {
            try {
                var request = HttpRequest.newBuilder(URI.create("http://127.0.0.1:8083" + exchange.getRequestURI()))
                        .timeout(Duration.ofSeconds(10)).header("Content-Type", "application/json")
                        .method(exchange.getRequestMethod(), HttpRequest.BodyPublishers.ofByteArray(
                                exchange.getRequestBody().readAllBytes())).build();
                var response = client.send(request, HttpResponse.BodyHandlers.ofByteArray());
                response.headers().firstValue("Content-Type").ifPresent(
                        value -> exchange.getResponseHeaders().set("Content-Type", value));
                exchange.sendResponseHeaders(response.statusCode(), response.body().length == 0 ? -1 : response.body().length);
                exchange.getResponseBody().write(response.body());
            } catch (Exception error) {
                error.printStackTrace();
                exchange.sendResponseHeaders(502, -1);
            } finally {
                exchange.close();
            }
        });
        callbacks.start();
        int passed = 0;
        int failed = 0;
        try {
            for (var id : scenarios) {
                System.out.println("DSP TCK selected: " + id);
                var setup = client.send(HttpRequest.newBuilder(URI.create("https://localhost:8000/_tck/scenario/" + id))
                        .timeout(Duration.ofSeconds(10)).POST(HttpRequest.BodyPublishers.noBody()).build(),
                        HttpResponse.BodyHandlers.ofString());
                if (setup.statusCode() != 204) {
                    throw new IllegalStateException("Scenario setup failed: " + setup.body());
                }
                var result = TckRuntime.Builder.newInstance().properties(config)
                        .addPackage("org.eclipse.dataspacetck.dsp.verification")
                        .monitor(new ConsoleMonitor(true, false))
                        .filters(descriptor -> FilterResult.includedIf(
                                !descriptor.isTest() || descriptor.getDisplayName().startsWith(id + ":")))
                        .build().execute();
                // Missing, disabled, aborted, and failed cases all fail this gate.
                if (result.getTestsFoundCount() == 1 && result.getTestsSucceededCount() == 1
                        && result.getFailures().isEmpty()) {
                    passed++;
                } else {
                    failed++;
                    System.out.println("DSP TCK failed or not executed: " + id);
                    result.getFailures().forEach(failure -> failure.getException().printStackTrace());
                }
            }
        } finally {
            callbacks.stop(0);
        }
        System.out.println("Passed tests: " + passed);
        System.out.println("Failed tests: " + failed);
        System.out.println(failed == 0 ? "All tests passed" : "Failures:");
        System.out.println("Test run complete");
        System.exit(failed == 0 ? 0 : 1);
    }
}
