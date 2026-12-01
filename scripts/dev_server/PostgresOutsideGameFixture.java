import io.github.sushiericworkspace.sushiericdatamodel.database.host.*;
import io.github.sushiericworkspace.sushiericdatamodel.database.run.*;
import java.nio.file.*;
import java.util.UUID;
import java.security.MessageDigest;

/** 専用fixtureの通常ゲームadmission。Minecraft server自体の起動受入とは区別する。 */
class PostgresOutsideGameFixture {
    static String hash(byte[] bytes) throws Exception {
        return java.util.HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(bytes));
    }
    public static void main(String[] args) {
        java.util.logging.Logger.getLogger("org.flywaydb").setLevel(java.util.logging.Level.OFF);
        boolean opened = false;
        try {
            var settings = PostgresOfflineLookupCodec.INSTANCE.decodeSettings(Files.readAllBytes(Path.of(args[0])));
            var host = PostgresWriterHost.Companion.approve(settings);
            try (var game = host.beginGame(host.readStatus(), UUID.randomUUID())) {
                opened = true;
                System.out.println("OPENED");
                System.out.flush();
                if (System.in.read() != 's') throw new IllegalArgumentException();
                Path player;
                try (var files = Files.list(Path.of(settings.getBinding().getWorldRoot()).resolve("playerdata"))) {
                    player = files.filter(Files::isRegularFile).findFirst().orElseThrow();
                }
                game.completeSave(new PostgresGameSaveEvidence(game.prepareSave(), PostgresSaveCompletion.COMPLETE,
                    PostgresSaveCompletion.COMPLETE, PostgresSaveCompletion.COMPLETE,
                    hash(Files.readAllBytes(Path.of(settings.getBinding().getWorldRoot()).resolve("level.dat"))),
                    hash(Files.readAllBytes(player))));
            }
            System.out.println("SAVED");
        } catch (Exception failure) {
            System.out.println(opened ? "UNKNOWN" : "REJECTED");
            System.exit(opened ? 3 : 2);
        }
    }
}
