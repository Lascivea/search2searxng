import uvicorn

if __name__ == "__main__":
    # Compose maps the user-configured host PORT to this fixed container port.
    uvicorn.run("grok_searxng.app:app", host="0.0.0.0", port=8080)
