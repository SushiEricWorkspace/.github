import io.github.sushiericworkspace.sushiericdatamodel.database.host.*;
import io.github.sushiericworkspace.sushiericdatamodel.database.run.*;
import java.nio.file.*;
import java.util.UUID;
import java.security.MessageDigest;

/** 専用受入のlive writer/close後dirtyを作る。M本人認証の代替にはしない。 */
class PostgresSnapshotWriterFixture {
    public static void main(String[] args) throws Exception {
        var settings = PostgresOfflineLookupCodec.INSTANCE.decodeSettings(Files.readAllBytes(Path.of(args[0])));
        var host = PostgresWriterHost.Companion.approve(settings);
        try (var game = host.beginGame(host.readStatus(), UUID.randomUUID())) {
            System.out.println("LIVE");
            System.out.flush();
            var input = new java.io.BufferedReader(new java.io.InputStreamReader(System.in));
            String command = input.readLine();
            if ("save".equals(command)) {
                byte[] raw = Files.readAllBytes(Path.of(settings.getBinding().getWorldRoot()).resolve("level.dat"));
                String hash = java.util.HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(raw));
                game.completeSave(new PostgresGameSaveEvidence(game.prepareSave(), PostgresSaveCompletion.COMPLETE,
                    PostgresSaveCompletion.COMPLETE, PostgresSaveCompletion.COMPLETE, hash, hash));
            } else if (!"dirty".equals(command)) throw new IllegalArgumentException();
        }
    }
}
