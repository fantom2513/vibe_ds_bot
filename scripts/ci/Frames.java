package ci.frames;

import com.sedmelluq.discord.lavaplayer.player.AudioLoadResultHandler;
import com.sedmelluq.discord.lavaplayer.player.AudioPlayer;
import com.sedmelluq.discord.lavaplayer.player.AudioPlayerManager;
import com.sedmelluq.discord.lavaplayer.player.event.AudioEventAdapter;
import com.sedmelluq.discord.lavaplayer.tools.FriendlyException;
import com.sedmelluq.discord.lavaplayer.track.AudioPlaylist;
import com.sedmelluq.discord.lavaplayer.track.AudioTrack;
import com.sedmelluq.discord.lavaplayer.track.playback.MutableAudioFrame;
import java.io.IOException;
import java.nio.ByteBuffer;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardCopyOption;
import java.util.Locale;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.atomic.AtomicReference;
import org.springframework.boot.context.event.ApplicationReadyEvent;
import org.springframework.context.event.EventListener;
import org.springframework.stereotype.Component;

@Component
public final class Frames {
    private static final Path TRIGGER = Path.of("/tmp/run-frames");
    private static final Path RESULT = Path.of("/tmp/frames-result");
    private static final int TIMEOUT_SECONDS = 30;
    private static final int FRAME_COUNT = 5;

    private final AudioPlayerManager manager;

    public Frames(AudioPlayerManager manager) {
        this.manager = manager;
    }

    @EventListener(ApplicationReadyEvent.class)
    public void startProbe() {
        Thread worker = new Thread(this::runProbe, "ci-audio-frames");
        worker.setDaemon(true);
        worker.start();
    }

    private void runProbe() {
        try {
            long deadline = deadlineAfter(120);
            while (!Files.exists(TRIGGER) && System.nanoTime() < deadline) {
                Thread.sleep(100);
            }
            if (!Files.exists(TRIGGER)) {
                publish("trigger timeout\n");
                return;
            }
            String soundcloud = Boolean.parseBoolean(System.getenv("CI_YOUTUBE_ONLY"))
                    ? "skipped"
                    : check("soundcloud", "https://soundcloud.com/nasa/apollo-11-thats-one-small-step-for-a-man");
            String youtube = check("youtube", "https://www.youtube.com/watch?v=jNQXAC9IVRw");
            publish("soundcloud " + soundcloud + "\nyoutube " + youtube + "\n");
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
        } catch (IOException failure) {
            System.err.println("ci-audio-frames could not publish the result");
        }
    }

    private static void publish(String result) throws IOException {
        Path temporary = Files.createTempFile(RESULT.getParent(), "frames-result-", ".tmp");
        try {
            Files.writeString(temporary, result);
            Files.move(temporary, RESULT, StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING);
        } finally {
            Files.deleteIfExists(temporary);
        }
    }

    private String check(String source, String identifier) throws InterruptedException {
        CompletableFuture<AudioTrack> loaded = new CompletableFuture<>();
        try {
            Future<Void> task = manager.loadItem(identifier, new AudioLoadResultHandler() {
                @Override
                public void trackLoaded(AudioTrack track) {
                    loaded.complete(track);
                }

                @Override
                public void playlistLoaded(AudioPlaylist playlist) {
                    loaded.complete(null);
                }

                @Override
                public void noMatches() {
                    loaded.complete(null);
                }

                @Override
                public void loadFailed(FriendlyException failure) {
                    loaded.completeExceptionally(failure);
                }
            });

            AudioTrack track;
            try {
                track = loaded.get(TIMEOUT_SECONDS, TimeUnit.SECONDS);
            } catch (TimeoutException timeout) {
                task.cancel(true);
                return "load_timeout";
            } catch (ExecutionException failure) {
                return "load_failed" + failureCode(failure);
            }
            if (track == null) {
                return "no_track";
            }
            if (!source.equals(track.getSourceManager().getSourceName())) {
                return "wrong_source";
            }
            return checkFrames(track);
        } catch (RuntimeException failure) {
            return "probe_failed" + failureCode(failure);
        }
    }

    private String checkFrames(AudioTrack track) throws InterruptedException {
        AudioPlayer player = manager.createPlayer();
        try {
            AtomicReference<String> playbackFailure = new AtomicReference<>();
            player.addListener(new AudioEventAdapter() {
                @Override
                public void onTrackException(AudioPlayer player, AudioTrack track, FriendlyException failure) {
                    playbackFailure.set("playback_failed" + failureCode(failure));
                }

                @Override
                public void onTrackStuck(AudioPlayer player, AudioTrack track, long thresholdMs) {
                    playbackFailure.set("playback_stuck");
                }
            });
            // Scaling volume forces decoding even if the source already streams Opus.
            player.setVolume(90);
            player.playTrack(track);
            MutableAudioFrame frame = new MutableAudioFrame(ByteBuffer.allocate(4096));
            int count = 0;
            long deadline = deadlineAfter(TIMEOUT_SECONDS);
            while (System.nanoTime() < deadline) {
                String failure = playbackFailure.get();
                if (failure != null) {
                    return failure;
                }
                if (player.provide(frame) && !frame.isTerminator() && frame.getDataLength() > 0) {
                    if (++count == FRAME_COUNT) {
                        failure = playbackFailure.get();
                        return failure == null ? "ok" : failure;
                    }
                } else if (player.getPlayingTrack() == null) {
                    return "ended_early";
                }
                Thread.sleep(20);
            }
            return "frames_timeout";
        } finally {
            player.destroy();
        }
    }

    private static String failureCode(Throwable failure) {
        for (int depth = 0; failure != null && depth < 8; depth++, failure = failure.getCause()) {
            String message = String.valueOf(failure.getMessage()).toLowerCase(Locale.ROOT);
            if (message.contains("confirm you")
                    && (message.contains("not a bot") || message.contains("not a robot"))) {
                return ":bot_check";
            }
            if (message.contains("unknown file format") || message.contains("unsupported format")) {
                return ":unsupported_format";
            }
            if (message.contains("429") || message.contains("too many requests")) {
                return ":rate_limited";
            }
        }
        return "";
    }

    private static long deadlineAfter(int seconds) {
        return System.nanoTime() + TimeUnit.SECONDS.toNanos(seconds);
    }
}
