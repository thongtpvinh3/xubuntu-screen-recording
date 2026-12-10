```mermaid
flowchart TD
    A([Start]) --> B[Initialize Benchmark]
    B --> C[Identify FFmpeg Process]
    C --> D[Identify Progress File and Segment List]
    D --> E[Collect Baseline]
    E --> F[Wait Until Sampling Deadline]
    F --> G[Read New FFmpeg Progress]
    G --> H{Valid Progress?}
    H -->|Yes| I[Store Frame Counters]
    H -->|No| J[Record Missing Sample or Error]
    I --> K{Continue Benchmark?}
    J --> K
    K -->|Yes| F
    K -->|No| L[Verify Service Invocation]
    L --> M[Read Completed Segments]
    M --> N[Calculate Metrics]
    N --> O[Actual Recording FPS]
    N --> P[Dropped Frame Rate]
    N --> Q[Recording Gap Duration]
    O --> R[Export CSV]
    P --> R
    Q --> R
    R --> S([Finish])

```