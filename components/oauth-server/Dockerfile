# podman build -t quay.io/jdanek/oauth-server:stable-2.x -f components/oauth-server/Dockerfile components/oauth-server/
# podman push quay.io/jdanek/oauth-server:stable-2.x
# kind load docker-image quay.io/jdanek/oauth-server:stable-2.x

FROM docker.io/library/golang:1.25 as builder
COPY go.mod go.sum ./
RUN go mod download
COPY oauth-server.go tls.go ./
RUN CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -o /oauth-server oauth-server.go tls.go

FROM scratch
COPY --from=builder /oauth-server oauth-server
ENTRYPOINT ["/oauth-server"]
