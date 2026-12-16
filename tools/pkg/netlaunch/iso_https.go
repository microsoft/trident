package netlaunch

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"math/big"
	"net"
	"net/http"
	"strconv"
	"time"

	log "github.com/sirupsen/logrus"
)

func startISOHTTPS(
	config ISOHTTPSConfig,
	announceIP string,
	iso []byte,
	isoLogFunc func(string),
) (string, func() error, error) {
	cert, err := isoHTTPSCertificate(config, announceIP)
	if err != nil {
		return "", nil, err
	}

	listener, err := net.Listen(
		"tcp4",
		net.JoinHostPort("", strconv.Itoa(int(config.ListenPort))),
	)
	if err != nil {
		return "", nil, fmt.Errorf("listen for ISO HTTPS requests: %w", err)
	}

	mux := http.NewServeMux()
	mux.HandleFunc("/provision.iso", isoHandler(iso, isoLogFunc))
	server := &http.Server{
		Handler:           mux,
		ReadHeaderTimeout: 10 * time.Second,
		TLSConfig: &tls.Config{
			MinVersion:   tls.VersionTLS12,
			Certificates: []tls.Certificate{cert},
		},
	}

	go func() {
		if err := server.ServeTLS(listener, "", ""); err != nil &&
			!errors.Is(err, http.ErrServerClosed) {
			log.WithError(err).Error("ISO HTTPS server failed")
		}
	}()

	port := listener.Addr().(*net.TCPAddr).Port
	address := net.JoinHostPort(announceIP, strconv.Itoa(port))
	isoURL := "https://" + address + "/provision.iso"
	log.WithField("url", isoURL).Info("Serving ISO over HTTPS")
	return isoURL, func() error {
		err := server.Close()
		// ServeTLS may not have registered the listener when cleanup starts.
		listener.Close()
		return err
	}, nil
}

func isoHTTPSCertificate(config ISOHTTPSConfig, announceIP string) (tls.Certificate, error) {
	if !config.SelfSigned {
		if config.CertFile == "" || config.KeyFile == "" {
			return tls.Certificate{}, fmt.Errorf("isoHttps requires certFile and keyFile, or selfSigned: true")
		}
		cert, err := tls.LoadX509KeyPair(config.CertFile, config.KeyFile)
		if err != nil {
			return tls.Certificate{}, fmt.Errorf("load ISO HTTPS certificate: %w", err)
		}
		return cert, nil
	}
	if config.CertFile != "" || config.KeyFile != "" {
		return tls.Certificate{}, fmt.Errorf("isoHttps.selfSigned cannot be combined with certFile or keyFile")
	}

	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return tls.Certificate{}, fmt.Errorf("generate ISO HTTPS key: %w", err)
	}
	serial, err := rand.Int(rand.Reader, new(big.Int).Lsh(big.NewInt(1), 128))
	if err != nil {
		return tls.Certificate{}, fmt.Errorf("generate ISO HTTPS certificate serial: %w", err)
	}
	now := time.Now()
	template := x509.Certificate{
		SerialNumber:          serial,
		NotBefore:             now.Add(-5 * time.Minute),
		NotAfter:              now.Add(24 * time.Hour),
		KeyUsage:              x509.KeyUsageDigitalSignature,
		ExtKeyUsage:           []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
		BasicConstraintsValid: true,
	}
	if ip := net.ParseIP(announceIP); ip != nil {
		template.IPAddresses = []net.IP{ip}
	} else {
		template.DNSNames = []string{announceIP}
	}
	der, err := x509.CreateCertificate(rand.Reader, &template, &template, &key.PublicKey, key)
	if err != nil {
		return tls.Certificate{}, fmt.Errorf("generate ISO HTTPS certificate: %w", err)
	}
	log.Warn("ISO HTTPS uses a per-invocation self-signed certificate; the BMC must accept it")
	return tls.Certificate{Certificate: [][]byte{der}, PrivateKey: key}, nil
}
