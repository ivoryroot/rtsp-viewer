package main

import (
	"bytes"
	"io"
	"strings"
	"testing"
)

func TestNoCloseWriterDoesNotExposeCloser(t *testing.T) {
	w := noCloseWriter{new(bytes.Buffer)}
	if _, ok := any(w).(io.Closer); ok {
		t.Fatal("relay wrapper must not expose Close for process stdout")
	}
}

func TestSourceURLFromStdin(t *testing.T) {
	got, err := sourceURL(true, nil, strings.NewReader("rtsp://camera/live\n"))
	if err != nil {
		t.Fatal(err)
	}
	if got != "rtsp://camera/live" {
		t.Fatalf("got %q", got)
	}
}

func TestSourceURLRejectsArgumentWithStdin(t *testing.T) {
	_, err := sourceURL(true, []string{"rtsp://camera/live"}, strings.NewReader(""))
	if err == nil {
		t.Fatal("expected conflicting source options to fail")
	}
}

func TestSourceURLRequiresOneSource(t *testing.T) {
	_, err := sourceURL(false, nil, strings.NewReader(""))
	if err == nil {
		t.Fatal("expected missing source to fail")
	}
}
