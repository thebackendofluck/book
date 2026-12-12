package mtls

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"math/big"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"

	"go.uber.org/zap"
)

func TestPreferredCurvesIncludesHybridPQFirst(t *testing.T) {
	curves := preferredCurves()
	if len(curves) == 0 || curves[0] != tls.X25519MLKEM768 {
		t.Fatalf("expected X25519MLKEM768 first, got %v", curves)
	}
	var hasX25519 bool
	for _, c := range curves {
		if c == tls.X25519 {
			hasX25519 = true
		}
	}
	if !hasX25519 {
		t.Fatalf("expected classical X25519 fallback, got %v", curves)
	}
}

func TestServerConfigCurvePreferences(t *testing.T) {
	srv := newTestServer(t)
	if got := srv.TLSConfig.CurvePreferences; len(got) == 0 || got[0] != tls.X25519MLKEM768 {
		t.Fatalf("top-level config curves = %v", got)
	}
	cfg, err := srv.TLSConfig.GetConfigForClient(&tls.ClientHelloInfo{})
	if err != nil {
		t.Fatal(err)
	}
	if len(cfg.CurvePreferences) == 0 || cfg.CurvePreferences[0] != tls.X25519MLKEM768 {
		t.Fatalf("per-handshake config curves = %v", cfg.CurvePreferences)
	}
}

// newTestServer builds an mTLS server around a throwaway CA and a leaf
// that serves as both server and client certificate.
func newTestServer(t *testing.T) *http.Server {
	t.Helper()
	srv, _, _ := newTestServerWithCerts(t)
	return srv
}

func writePEM(t *testing.T, path, typ string, der []byte) {
	t.Helper()
	if err := os.WriteFile(path, pem.EncodeToMemory(&pem.Block{Type: typ, Bytes: der}), 0o600); err != nil {
		t.Fatal(err)
	}
}

func newTestServerWithCerts(t *testing.T) (*http.Server, *x509.CertPool, tls.Certificate) {
	t.Helper()
	dir := t.TempDir()

	caKey, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	caTmpl := &x509.Certificate{
		SerialNumber:          big.NewInt(1),
		Subject:               pkix.Name{CommonName: "test-ca"},
		NotBefore:             time.Now().Add(-time.Hour),
		NotAfter:              time.Now().Add(time.Hour),
		IsCA:                  true,
		BasicConstraintsValid: true,
		KeyUsage:              x509.KeyUsageCertSign | x509.KeyUsageDigitalSignature,
	}
	caDER, err := x509.CreateCertificate(rand.Reader, caTmpl, caTmpl, &caKey.PublicKey, caKey)
	if err != nil {
		t.Fatal(err)
	}
	caCert, _ := x509.ParseCertificate(caDER)

	leafKey, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	leafTmpl := &x509.Certificate{
		SerialNumber: big.NewInt(2),
		Subject:      pkix.Name{CommonName: "test-caller"},
		NotBefore:    time.Now().Add(-time.Hour),
		NotAfter:     time.Now().Add(time.Hour),
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth, x509.ExtKeyUsageClientAuth},
		DNSNames:     []string{"localhost"},
		IPAddresses:  []net.IP{net.ParseIP("127.0.0.1")},
	}
	leafDER, err := x509.CreateCertificate(rand.Reader, leafTmpl, caCert, &leafKey.PublicKey, caKey)
	if err != nil {
		t.Fatal(err)
	}
	keyDER, _ := x509.MarshalECPrivateKey(leafKey)

	certFile := filepath.Join(dir, "tls.crt")
	keyFile := filepath.Join(dir, "tls.key")
	caFile := filepath.Join(dir, "ca.crt")
	writePEM(t, certFile, "CERTIFICATE", leafDER)
	writePEM(t, keyFile, "EC PRIVATE KEY", keyDER)
	writePEM(t, caFile, "CERTIFICATE", caDER)

	cw, err := NewCertWatcher(certFile, keyFile, caFile, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}
	srv := NewMTLSServer("127.0.0.1:0", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	}), cw, []string{"test-caller"})

	pool := x509.NewCertPool()
	pool.AddCert(caCert)
	clientCert, err := tls.X509KeyPair(
		pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: leafDER}),
		pem.EncodeToMemory(&pem.Block{Type: "EC PRIVATE KEY", Bytes: keyDER}),
	)
	if err != nil {
		t.Fatal(err)
	}
	return srv, pool, clientCert
}

// Needs Go 1.25+ because ConnectionState.CurveID was added in that release.
func TestLoopbackHandshakeNegotiatesHybridPQ(t *testing.T) {
	srv, pool, clientCert := newTestServerWithCerts(t)

	ts := httptest.NewUnstartedServer(srv.Handler)
	ts.TLS = srv.TLSConfig
	ts.StartTLS()
	defer ts.Close()

	conn, err := tls.Dial("tcp", ts.Listener.Addr().String(), &tls.Config{
		RootCAs:      pool,
		Certificates: []tls.Certificate{clientCert},
		ServerName:   "localhost",
		MinVersion:   tls.VersionTLS13,
	})
	if err != nil {
		t.Fatalf("handshake failed: %v", err)
	}
	defer conn.Close()

	if got := conn.ConnectionState().CurveID; got != tls.X25519MLKEM768 {
		t.Fatalf("negotiated %v, want X25519MLKEM768", got)
	}
}
