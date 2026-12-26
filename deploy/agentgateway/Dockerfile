FROM ghcr.io/agentgateway/agentgateway:latest

COPY config.yaml /config/config.yaml

EXPOSE 8080

ENTRYPOINT ["/app/agentgateway", "-f", "/config/config.yaml"]
