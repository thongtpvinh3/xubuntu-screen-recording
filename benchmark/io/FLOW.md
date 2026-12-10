```mermaid
flowchart TD
    A([Start]) --> B["Initialize Benchmark"]
    B --> C["Identify Service Cgroup"]
    C --> D["Identify Recording Storage"]
    D --> E["Collect Baseline and Existing Videos"]
    E --> F["Wait Until Sampling Deadline"]
    F --> G["Read io.stat and Block Device stat"]
    G --> H{"Valid Sample?"}
    H -->|Yes| I["Store I/O Sample"]
    H -->|No| J["Record Invalid Sample"]
    I --> K{"60 minutes elapsed or stop requested?"}
    J --> K
    K -->|No| F
    K -->|Yes| L["Identify Completed Video Segments"]
    L --> M["Calculate Metrics"]
    M --> N["IO-01: Write Throughput"]
    M --> O["IO-02: Disk Busy Time"]
    M --> P["IO-03: Storage Consumption Rate"]
    N --> Q["Export CSV"]
    O --> Q
    P --> Q
    Q --> R["Finish Benchmark"]
    R --> S([End])

```