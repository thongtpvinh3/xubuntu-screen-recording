```mermaid
flowchart TD
    A([Start]) --> B["01 - Initialize Benchmark"]
    B --> C["02 - Identify FFmpeg"]
    C --> D["03 - Collect Baseline"]
    D --> E["04 - Collect CPU Sample"]
    E --> F["05 - Validate Sample"]
    F --> G{"Valid interval?"}
    G -->|Yes| H["Calculate and Store CPU Usage"]
    G -->|No| I["Discard interval / Reset Baseline"]
    H --> J{"60 minutes elapsed or stop requested?"}
    I --> J
    J -->|No| E
    J -->|Yes| K["06 - Calculate Avg, P95, Peak"]
    K --> L["07 - Export CSV"]
    L --> M["08 - Finish Benchmark"]
    M --> N([End])
    class K,L success

```