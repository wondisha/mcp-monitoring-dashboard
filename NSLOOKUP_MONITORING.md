# NSLookup Monitoring for Always On Availability Groups

## Overview
This enhancement adds DNS monitoring capabilities using `nslookup` to the monitoring dashboard. This is particularly useful for monitoring Always On Availability Group (AG) listeners where IP addresses can become stale during failover events.

## Problem Statement
When an Always On Availability Group fails over from one node to another, the DNS entry for the AG listener should update to point to the new primary node. However, DNS caching and propagation delays can cause stale IP addresses to persist, leading to connection failures.

## Solution
The `NSLookupMonitor` class performs DNS lookups on configured hostnames (such as AG listeners) and tracks:
- Current IP address(es) resolved from DNS
- Resolution time (to detect slow DNS)
- Changes from expected IP addresses
- Multiple IP addresses (for load-balanced scenarios)

## Features

### 1. DNS Resolution Monitoring
- Uses Python's `socket.getaddrinfo()` for fast, reliable DNS resolution
- Optional fallback to system `nslookup` command for detailed information
- Tracks resolution time in milliseconds
- Detects slow DNS resolution based on configurable thresholds

### 2. IP Address Change Detection
- Compare current IP against expected IP address
- Alert when IP address changes (indicating potential failover)
- Track multiple IP addresses (common in load-balanced configurations)

### 3. Dashboard Integration
- Visual display of DNS status with color-coded indicators:
  - 🟢 Green: Successful resolution
  - 🟡 Yellow: Slow resolution or multiple IPs detected
  - 🔴 Red: Resolution failure or IP mismatch
- Shows hostname, IP address(es), resolution time, and last check timestamp

## Configuration

### Adding NSLookup Monitor to Environment

Edit `monitoring_environments.yaml` and add entries like:

```yaml
environments:
  prod:
    databases:
      # SQL Server Production - AlwaysOn AG Listener
      - type: "sqlserver"
        name: "PROD-SQL-AG"
        server: "PROD-AG-LISTENER.company.local"
        database: "ProdDB"
        auth: "sql"
        username: "prod_monitor"
        password: "${SQL_PROD_PASSWORD}"
      
      # NSLookup Monitor - AlwaysOn AG Listener DNS Check
      - type: "nslookup"
        name: "PROD-AG-LISTENER DNS"
        hostname: "PROD-AG-LISTENER.company.local"
        expected_ip: "10.0.1.100"  # Optional: Expected primary IP
        use_nslookup_command: false  # Use Python socket (faster)
```

### Thresholds Configuration

```yaml
thresholds:
  nslookup:
    # DNS resolution thresholds
    resolution_time_warning_ms: 1000  # Warn if DNS takes > 1 second
    resolution_time_critical_ms: 5000  # Critical if DNS takes > 5 seconds
    
    # IP change detection
    alert_on_ip_change: true  # Alert when IP changes from expected
    alert_on_multiple_ips: false  # Alert when multiple IPs returned
    
    # Resolution failure
    consecutive_failures_critical: 3  # Alert after 3 consecutive failures
```

## Usage

### Running the Dashboard

```bash
# Monitor all environments
python3 mcp_dashboard_multi.py --config monitoring_environments.yaml --env all

# Monitor specific environment (e.g., production)
python3 mcp_dashboard_multi.py --config monitoring_environments.yaml --env prod

# Run without opening browser
python3 mcp_dashboard_multi.py --config monitoring_environments.yaml --env prod --no-browser

# Enable debug logging
python3 mcp_dashboard_multi.py --config monitoring_environments.yaml --env prod --debug
```

### Interpreting Results

The dashboard displays the following information for each NSLookup monitor:

| Field | Description |
|-------|-------------|
| **Hostname** | The DNS name being monitored |
| **DNS Status** | SUCCESS or ERROR |
| **IP Address(es)** | Current IP address(es) resolved from DNS |
| **Resolution Time** | Time taken to resolve DNS (in milliseconds) |
| **IP Status** | Shows warning if IP changed from expected |
| **Expected IP** | The IP address that was expected (if configured) |
| **Multiple IPs** | Warning if multiple IPs detected (may indicate load balancing) |
| **Last Check** | Timestamp of the last DNS check |

## Use Cases

### 1. Always On Availability Group Monitoring
Monitor AG listener DNS to detect stale IPs after failover:
```yaml
- type: "nslookup"
  name: "AG-Listener-DNS"
  hostname: "AG-LISTENER.company.local"
  expected_ip: "10.0.1.100"  # Primary node IP
```

### 2. Load Balancer Health Check
Monitor load-balanced endpoints:
```yaml
- type: "nslookup"
  name: "Web-LoadBalancer-DNS"
  hostname: "www.company.com"
  # Multiple IPs expected for load balancing
```

### 3. DNS Propagation Monitoring
Track DNS changes during migrations or updates:
```yaml
- type: "nslookup"
  name: "Migration-Target-DNS"
  hostname: "new-server.company.com"
  expected_ip: "10.0.2.200"  # New IP after migration
```

## Troubleshooting

### DNS Resolution Failures
If DNS resolution fails (`ERROR` status):
1. Verify hostname is correct and resolvable
2. Check DNS server configuration
3. Test with system `nslookup` command: `nslookup <hostname>`
4. Check firewall/network connectivity to DNS servers

### Slow DNS Resolution
If resolution time exceeds threshold:
1. Check DNS server load and response time
2. Review DNS caching configuration
3. Consider using local DNS caching (e.g., dnsmasq)
4. Verify network latency to DNS servers

### IP Address Changes
If IP address changes unexpectedly:
1. Verify AG failover has occurred (check SQL Server cluster status)
2. Check DNS TTL settings - may be too short or too long
3. Review DNS server logs for updates
4. Confirm expected_ip is set to correct primary IP

### Multiple IP Addresses
If multiple IPs detected when not expected:
1. Check if load balancing is configured
2. Review DNS round-robin configuration
3. Verify AG listener configuration (should return single IP)
4. Check for stale DNS records

## Best Practices

### 1. Set Expected IP Address
Always set `expected_ip` for critical services like AG listeners:
```yaml
expected_ip: "10.0.1.100"  # Primary node IP
```

### 2. Monitor Both Sides
Monitor both the AG listener and individual nodes:
```yaml
# AG Listener
- type: "nslookup"
  name: "AG-Listener-DNS"
  hostname: "AG-LISTENER.company.local"

# Primary Node
- type: "sqlserver"
  name: "Primary-SQL"
  server: "SQL-NODE1.company.local"
  
# Secondary Node
- type: "sqlserver"
  name: "Secondary-SQL"
  server: "SQL-NODE2.company.local"
```

### 3. Regular Threshold Review
Review and adjust thresholds based on your environment:
- Start with conservative values (1000ms)
- Monitor actual resolution times
- Adjust based on network conditions

### 4. Combine with Database Monitoring
Use NSLookup monitoring alongside database monitoring for complete visibility:
- NSLookup shows DNS layer issues
- Database monitoring shows connection and query issues
- Together they provide end-to-end monitoring

## Technical Details

### Implementation
The `NSLookupMonitor` class:
- Extends `DatabaseMonitor` base class
- Uses Python's `socket.getaddrinfo()` for DNS resolution
- Optionally uses subprocess to call system `nslookup` command
- Returns metrics in consistent format with other monitors

### Performance
- DNS resolution via socket: < 10ms (typical)
- DNS resolution via nslookup command: 50-200ms (typical)
- Parallel execution with ThreadPoolExecutor (up to 10 concurrent)

### Dependencies
- Python 3.6+ (socket module - built-in)
- Optional: nslookup command (system utility)

## Example Output

```
Testing NSLookup Monitor Functionality
======================================================================

--- Test: AG Listener ---
Name: PROD-AG-LISTENER DNS
Hostname: PROD-AG-LISTENER.company.local
Status: SUCCESS
DNS Status: SUCCESS
IP Addresses: 10.0.1.100
Resolution Time: 5 ms
IP Count: 1
----------------------------------------------------------------------

--- Test: After Failover ---
Name: PROD-AG-LISTENER DNS
Hostname: PROD-AG-LISTENER.company.local
Status: SUCCESS
DNS Status: SUCCESS
IP Addresses: 10.0.1.101
Resolution Time: 8 ms
IP Count: 1
⚠️  WARNING: IP address changed from expected!
   Expected: 10.0.1.100
   Current: ['10.0.1.101']
----------------------------------------------------------------------
```

## Future Enhancements

Potential future improvements:
1. **Historical Tracking**: Store IP change history in database
2. **Email Alerts**: Send notifications on IP changes or failures
3. **DNS Cache Monitoring**: Track DNS TTL and cache behavior
4. **Geolocation**: Show geographic location of resolved IPs
5. **Reverse DNS**: Perform reverse lookups to verify PTR records
6. **DNS Server Monitoring**: Monitor specific DNS servers directly

## Related Files

- `mcp_dashboard_multi.py` - Main dashboard script with NSLookupMonitor class
- `monitoring_environments.yaml` - Configuration file with nslookup entries
- `test_monitoring_config.yaml` - Example test configuration

## Summary

✅ **DNS Monitoring**: Real-time DNS resolution monitoring  
✅ **IP Change Detection**: Alerts when IP addresses change  
✅ **Performance Tracking**: Monitors DNS resolution time  
✅ **Dashboard Integration**: Visual display with color-coded status  
✅ **Flexible Configuration**: Easy YAML-based setup  
✅ **Production Ready**: Tested and working with Python 3.6+

The NSLookup monitoring feature provides essential DNS-layer visibility for Always On Availability Groups and other critical infrastructure, helping to detect and troubleshoot IP staleness issues during failover events.
