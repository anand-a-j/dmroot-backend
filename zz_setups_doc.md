







│   ├── connected_accounts/
│   │   ├── __init__.py
│   │   ├── policies.py
│   │   ├── repository.py
│   │   ├── router.py
│   │   ├── schema.py
│   │   ├── service.py
│   │   │
│   │   └── providers/
│   │       └── instagram/
│   │           ├── oauth_service.py
│   │           └── token_service.py



docker compose up -d
uvicorn app.main:app --reload

stop the server
