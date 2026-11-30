import io.github.sushiericworkspace.sushiericdatamodel.database.host.*;
import io.github.sushiericworkspace.sushiericdatamodel.database.run.*;
import kotlinx.serialization.json.Json;
import java.nio.file.*;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.UUID;

/** 専用受入fixtureだけで公開writerの正常点と公開SnapshotHostの実snapshotを作る。 */
class PostgresAllocationFixture {
    static String hash(byte[] raw) throws Exception {
        return java.util.HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(raw));
    }
    static PostgresNewGameSettings worldSettings(PostgresNewGameSettings s, String world) {
        return new PostgresNewGameSettings(s.getFormat(), s.getConnectionReference(), s.getDeploymentUuid(),
            s.getDatabaseUuid(), s.getWorldUuid(), s.getGeneration(), world, s.getOwnershipDirectory(),
            s.getOperationId(), s.getRequestSha256(), s.getCapacityConfirmationSha256(), s.getOwnerRole(),
            s.getConnection(), s.getSecretRoot(), s.getSecretFile());
    }
    public static void main(String[] args) {
        java.util.logging.Logger.getLogger("org.flywaydb").setLevel(java.util.logging.Level.OFF);
        try {
            var settings = PostgresNewGameCodec.INSTANCE.decodeSettings(Files.readAllBytes(Path.of(args[1])));
            Path shop = Path.of(args[2]).toRealPath();
            Path output = Path.of(args[3]);
            var binding = PostgresNewGameHost.Companion.approve(settings).getBinding();
            var shopIdentity = PostgresNewGameHost.Companion.approve(worldSettings(settings, shop.toString())).getBinding().getWorldIdentity();
            var lookup = new PostgresOfflineLookupSettings(1, binding, new PostgresRunShopBinding(shop.toString(), shopIdentity),
                settings.getOperationId(), settings.getRequestSha256(), settings.getCapacityConfirmationSha256(),
                settings.getConnection(), settings.getSecretRoot(), settings.getSecretFile());
            Files.write(output.resolve("lookup.json"), PostgresOfflineLookupCodec.INSTANCE.encodeSettings(lookup), StandardOpenOption.CREATE_NEW);
            if (args[0].equals("lookup")) return;
            if (!args[0].equals("snapshot")) throw new IllegalArgumentException();
            var writer = PostgresWriterHost.Companion.approve(lookup);
            PostgresRunStatus saved;
            Path world = Path.of(binding.getWorldRoot());
            try (var game = writer.beginGame(writer.readStatus(), UUID.randomUUID())) {
                UUID player = UUID.randomUUID();
                game.initializeAccount(player, 100L);
                byte[] worldBytes = "S3 dedicated world fixture".getBytes(StandardCharsets.UTF_8);
                byte[] playerBytes = "S3 dedicated player fixture".getBytes(StandardCharsets.UTF_8);
                Files.write(world.resolve("level.dat"), worldBytes, StandardOpenOption.CREATE_NEW);
                Files.createDirectory(world.resolve("playerdata"));
                Files.write(world.resolve("playerdata").resolve(player + ".dat"), playerBytes, StandardOpenOption.CREATE_NEW);
                saved = game.completeSave(new PostgresGameSaveEvidence(game.prepareSave(), PostgresSaveCompletion.COMPLETE,
                    PostgresSaveCompletion.COMPLETE, PostgresSaveCompletion.COMPLETE, hash(worldBytes), hash(playerBytes)));
            }
            Files.write(output.resolve("source-point.json"), PostgresRunCodec.INSTANCE.encode(saved.getState()), StandardOpenOption.CREATE_NEW);
            var runtime = new PostgresSnapshotRuntime(args[4], args[5], args[6], args[6]);
            Path media = output.resolve("snapshot");
            try (var session = PostgresSnapshotHost.Companion.approve(lookup, media, runtime)
                    .open(saved, UUID.randomUUID(), hash("S3 actual snapshot".getBytes(StandardCharsets.UTF_8)))) {
                Files.write(output.resolve("plan.json"), PostgresSnapshotCodec.INSTANCE.encodePlan(session.getPlan()), StandardOpenOption.CREATE_NEW);
                System.out.println("READY");
                System.out.flush();
                var input = new java.io.BufferedReader(new java.io.InputStreamReader(System.in, StandardCharsets.UTF_8));
                String completion = input.readLine();
                if (completion == null || !completion.matches("complete [0-9a-f]{64}")) throw new IllegalArgumentException();
                var snapshot = session.complete(new PostgresSnapshotCaptureEvidence(session.getPlanSha256(),
                    PostgresSaveCompletion.COMPLETE, PostgresSaveCompletion.COMPLETE, completion.substring(9)));
                Files.write(output.resolve("snapshot.sha256"), snapshot.getSha256().getBytes(StandardCharsets.US_ASCII), StandardOpenOption.CREATE_NEW);
            }
            var failure = PostgresSnapshotHost.Companion.observeFailure(lookup);
            Files.writeString(output.resolve("failure.json"), Json.Default.encodeToString(PostgresFailedGeneration.Companion.serializer(), failure),
                StandardOpenOption.CREATE_NEW);
            System.out.println("COMPLETE");
        } catch (Exception failure) {
            // 接続設定や秘密を含み得る例外messageは出力しない。
            System.err.println(failure.getClass().getName());
            for (var frame : failure.getStackTrace()) System.err.println(frame);
            System.exit(3);
        }
    }
}
