package localgoose

import (
	"strings"
	"testing"
	"time"
	"unicode/utf8"
)

func TestPiecesAndJoin(t *testing.T) {
	msg := strings.Repeat("a反🧪", 100000) + "尾"
	cut := pieces(msg, pieceChars)
	if len(cut) != 3 {
		t.Fatal(len(cut))
	}
	var j joiner
	for i, d := range cut {
		if n := utf8.RuneCountInString(d); n > pieceChars || !utf8.ValidString(d) {
			t.Fatal("切断了一个字，或者一段太长", n)
		}
		got, done, err := j.add(d, i < len(cut)-1)
		if err != nil || done != (i == len(cut)-1) || done && got != msg {
			t.Fatal("拼回来不一样", i, err)
		}
	}
	if got := pieces("", 5); len(got) != 1 || got[0] != "" {
		t.Error("空的也是一条")
	}
	if got := pieces("12345", 5); len(got) != 1 {
		t.Error("正好一段的不该多出一段空的", got)
	}
	// 拼到超过上限就报错，不悄悄丢
	var big joiner
	half := strings.Repeat("x", maxACP/2)
	big.add(half, true)
	if _, _, err := big.add(half, true); err != nil {
		t.Error("正好 16 MB 应该能过", err)
	}
	if _, _, err := big.add("x", false); err != errTooBig {
		t.Error("超过 16 MB 要报错", err)
	}
}

// 最坏的一段（每个字符都要写成 \u0000 这样）也装得进一帧。
func TestPieceFitsInAFrame(t *testing.T) {
	if n := len(encode(acpFrame{Ch: "acp", D: strings.Repeat("\x01", pieceChars), More: true})); n > maxFrame {
		t.Fatal(n)
	}
}

func TestQueueBlocksWhenFullAndSendsUrgentFirst(t *testing.T) {
	q := newQueue(10)
	q.push(make([]byte, 6))
	in := make(chan bool, 1)
	go func() { in <- q.push(make([]byte, 7)) }()
	select {
	case <-in:
		t.Fatal("满了还收")
	case <-time.After(50 * time.Millisecond):
	}
	q.first([]byte("ping"))
	if b, _ := q.pop(); string(b) != "ping" {
		t.Fatal("插队的没先出来")
	}
	if b, _ := q.pop(); len(b) != 6 {
		t.Fatal(len(b))
	}
	if !<-in {
		t.Fatal("腾出地方以后应该放得进")
	}
	q.close([]byte("bye"))
	if b, ok := q.pop(); !ok || string(b) != "bye" {
		t.Fatal("关的时候：排着的不要了，只发最后一句", string(b))
	}
	if _, ok := q.pop(); ok || q.push([]byte("x")) {
		t.Fatal("关了以后不收不发")
	}
	// 比上限还大的一条，空着的时候要放得进，不然永远卡住
	if !newQueue(3).push(make([]byte, 9)) {
		t.Fatal()
	}
}
