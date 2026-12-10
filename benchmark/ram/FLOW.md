```mermaid
flowchart TD
    A([Start]) --> B["01 - Initialize Benchmark"]
    B --> C["02 - Identify Service Cgroup"]
    C --> D["03 - Validate Data Source"]
    D --> E["Wait Until Sampling Deadline"]
    E --> F["04 - Read memory.current"]
    F --> G["05 - Validate Sample"]
    G --> H{"Valid sample?"}
    H -->|Yes| I["Store Memory Usage"]
    H -->|No| J["Record Invalid or Missed Sample"]
    I --> K{"60 minutes elapsed or stop requested?"}
    J --> K
    K -->|No| E
    K -->|Yes| L["06 - Calculate Memory Metrics"]
    L --> M["Average Memory Usage"]
    L --> N["P95 Memory Usage"]
    L --> O["Peak Memory Usage"]
    M --> P["07 - Export CSV"]
    N --> P
    O --> P
    P --> Q["08 - Finish Benchmark"]
    Q --> R([End])
```