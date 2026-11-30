import io.github.sushiericworkspace.sushiericdatamodel.database.host.*;
import io.github.sushiericworkspace.sushiericdatamodel.database.run.*;
import java.nio.file.*;
import java.util.UUID;
import java.security.MessageDigest;

/** 公開SnapshotHostの一操作だけを保持する。媒体処理・SQL・H sessionは提供しない。 */
class PostgresSnapshotSession {
    static String hash(byte[] bytes) throws Exception {
        return java.util.HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(bytes));
    }
    static void line(byte[] bytes) throws Exception {
        System.out.write(bytes);
        System.out.write('\n');
        System.out.flush();
        if (System.out.checkError()) throw new java.io.IOException();
    }
    public static void main(String[] args) {
        java.util.logging.Logger.getLogger("org.flywaydb").setLevel(java.util.logging.Level.OFF);
        try {
            if (args.length == 7 && args[0].equals("verify")) {
                var runtime = new PostgresSnapshotRuntime(args[3], args[4], args[5], args[6]);
                var verified = PostgresSnapshotHost.Companion.verify(Path.of(args[1]), args[2], runtime);
                line(PostgresSnapshotCodec.INSTANCE.encodeManifest(verified.getManifest()));
            } else if (args.length == 10 && args[0].equals("capture")) {
                var settings = PostgresOfflineLookupCodec.INSTANCE.decodeSettings(Files.readAllBytes(Path.of(args[1])));
                byte[] expected = Files.readAllBytes(Path.of(args[2]));
                var status = new PostgresRunStatus(hash(expected), PostgresRunCodec.INSTANCE.decode(expected));
                var runtime = new PostgresSnapshotRuntime(args[6], args[7], args[8], args[9]);
                try (var session = PostgresSnapshotHost.Companion.approve(settings, Path.of(args[3]), runtime)
                        .open(status, UUID.fromString(args[4]), args[5])) {
                    line(PostgresSnapshotCodec.INSTANCE.encodePlan(session.getPlan()));
                    var input = new java.io.BufferedReader(new java.io.InputStreamReader(System.in, java.nio.charset.StandardCharsets.UTF_8));
                    String command = input.readLine();
                    if (command == null || !command.matches("complete [0-9a-f]{64}")) throw new IllegalArgumentException();
                    var verified = session.complete(new PostgresSnapshotCaptureEvidence(session.getPlanSha256(),
                        PostgresSaveCompletion.COMPLETE, PostgresSaveCompletion.COMPLETE, command.substring(9)));
                    line(PostgresSnapshotCodec.INSTANCE.encodeManifest(verified.getManifest()));
                    line(PostgresRunCodec.INSTANCE.encode(PostgresWriterHost.Companion.approve(settings).readStatus().getState()));
                    if (!"close".equals(input.readLine())) throw new IllegalArgumentException();
                }
            } else throw new IllegalArgumentException();
        } catch (Exception failure) {
            // 例外本文には接続情報が含まれ得るため公開しない。
            System.exit(3);
        }
    }
}
