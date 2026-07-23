// Command rtsp-bridge receives RTSP with go2rtc and emits MPEG-TS on stdout.
// It deliberately has no server, listener, HTTP API, WebSocket, or published port.
package main

import (
	"bufio"
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/AlexxIT/go2rtc/pkg/core"
	"github.com/AlexxIT/go2rtc/pkg/mpegts"
	"github.com/AlexxIT/go2rtc/pkg/rtsp"
)

var errNoVideo = errors.New("camera has no supported H264/H265 video track")

// Prevent a relay teardown from closing the process-wide stdout. Each
// reconnect gets a fresh go2rtc WriteBuffer but keeps the same anonymous pipe.
type noCloseWriter struct{ io.Writer }

func main() {
	transport := flag.String("transport", "tcp", "RTSP transport: tcp, udp, or auto")
	maxBackoff := flag.Duration("max-backoff", 10*time.Second, "maximum reconnect delay")
	urlStdin := flag.Bool("url-stdin", false, "read the RTSP URL from stdin")
	flag.Parse()

	rawURL, err := sourceURL(*urlStdin, flag.Args(), os.Stdin)
	if err != nil {
		fmt.Fprintf(os.Stderr, "rtsp-bridge: %v\n", err)
		os.Exit(2)
	}
	if *transport != "tcp" && *transport != "udp" && *transport != "auto" {
		log.Fatalf("invalid transport %q", *transport)
	}

	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	backoff := time.Second
	for ctx.Err() == nil {
		if err := relay(ctx, os.Stdout, rawURL, *transport); err != nil && ctx.Err() == nil {
			log.Printf("stream ended: %v; reconnecting in %s", err, backoff)
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(backoff):
		}
		backoff *= 2
		if backoff > *maxBackoff {
			backoff = *maxBackoff
		}
	}
}

func sourceURL(fromStdin bool, args []string, input io.Reader) (string, error) {
	if fromStdin {
		if len(args) != 0 {
			return "", errors.New("do not combine --url-stdin with a URL argument")
		}
		scanner := bufio.NewScanner(input)
		if !scanner.Scan() || scanner.Text() == "" {
			return "", errors.New("no RTSP URL received on stdin")
		}
		return scanner.Text(), nil
	}
	if len(args) != 1 {
		return "", errors.New("usage: rtsp-bridge [options] rtsp://camera/stream")
	}
	return args[0], nil
}

func relay(ctx context.Context, output io.Writer, rawURL, transport string) error {
	client := rtsp.NewClient(rawURL)
	client.Media = "video,audio"
	if transport != "auto" {
		client.Transport = transport
	}
	if err := client.Dial(); err != nil {
		return fmt.Errorf("dial: %w", err)
	}
	defer client.Stop()
	if err := client.Describe(); err != nil {
		return fmt.Errorf("describe: %w", err)
	}

	consumer := mpegts.NewConsumer()
	defer consumer.Stop()
	videoAdded := false
	for _, media := range client.GetMedias() {
		if media.Direction != core.DirectionRecvonly {
			continue
		}
		for _, codec := range media.Codecs {
			isVideo := media.Kind == core.KindVideo &&
				(codec.Name == core.CodecH264 || codec.Name == core.CodecH265)
			isAudio := media.Kind == core.KindAudio && codec.Name == core.CodecAAC
			if (!isVideo || videoAdded) && !isAudio {
				continue
			}
			track, err := client.GetTrack(media, codec)
			if err != nil {
				return fmt.Errorf("setup %s: %w", codec.Name, err)
			}
			if err = consumer.AddTrack(media, codec, track); err != nil {
				return fmt.Errorf("mux %s: %w", codec.Name, err)
			}
			if isVideo {
				videoAdded = true
			}
			break
		}
	}
	if !videoAdded {
		return errNoVideo
	}

	streamDone := make(chan error, 1)
	go func() { streamDone <- client.Start() }()
	writeDone := make(chan error, 1)
	go func() {
		_, err := consumer.WriteTo(noCloseWriter{output})
		writeDone <- err
	}()

	select {
	case <-ctx.Done():
		_ = client.Stop()
		_ = consumer.Stop()
		return ctx.Err()
	case err := <-streamDone:
		_ = consumer.Stop()
		if err == nil {
			return io.EOF
		}
		return err
	case err := <-writeDone:
		_ = client.Stop()
		return err
	}
}
