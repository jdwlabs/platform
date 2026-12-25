# Build context is cli/ (see the release workflow's `context:` and
# `docker build -f cmd/admin-page-switch/Dockerfile .` from cli/).
#
# The same base digests as the other binaries' images, so they move together.
FROM golang:1.27-bookworm@sha256:d545147393d9f53226bb60624f0f53a6173493c9d3eb456ec800e15b9152036e AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
# CGO_ENABLED=0 is load-bearing, not defensive: the runtime stage below is
# distroless/static, which carries no libc for a cgo binary to dynamically
# link against.
RUN CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" \
    -o /out/admin-page-switch ./cmd/admin-page-switch

FROM gcr.io/distroless/static-debian12:nonroot@sha256:afa5c872c891853ca7fcf1f12c3edb23f7eeef36189728842dd51042ff57f7ab
COPY --from=build /out/admin-page-switch /admin-page-switch
USER nonroot:nonroot
EXPOSE 8080
ENTRYPOINT ["/admin-page-switch"]
