"""Render the host inspection adapter offline. Never call the notification entrypoint."""
import argparse
from pathlib import Path
import subprocess


def render(source):
    call = '\n    check_hrs_acceptance_source\n'
    if (source.count(call) != 1 or
            source.count('inspection_container_inventory.py" --inspection') != 1):
        raise ValueError('unexpected inspection adapter')
    replacement = '''
    case "${TRADING_PORTFOLIO:-legacy}" in
        legacy) check_hrs_acceptance_source ;;
        four-v1)
            for unit in hrs-entry-protocol.timer trading-hrs-acceptance.timer trading-hrs-observation-report.timer; do
                if ! status=$(systemctl show -p ActiveState -p UnitFileState "$unit") ||
                    [[ "$(printf '%s\\n' "$status" | LC_ALL=C sort)" != $'ActiveState=inactive\\nUnitFileState=disabled' ]]; then
                    record_result "ERROR" "HRS 退役定时器状态异常 $unit"
                fi
            done ;;
        *) record_result "ERROR" "未知巡检配置" ;;
    esac
'''
    inventory = 'inspection_container_inventory.py" --inspection'
    marker = '            active) CONTAINERS+='
    if marker in source:
        if source.count(marker) != 1:
            raise ValueError('ambiguous inspection inventory')
        source = source.replace(inventory, inventory + ' --lab-receipts "$SCRIPT_DIR/four-labs.json"')
        source = source.replace(marker, '            lab) record_result "OK" "$detail" ;;\n'
                                '            lab_warn) record_result "WARN" "$detail" ;;\n' + marker)
        commands = [line for line in source.splitlines()
                    if 'ALL_ERRORS=$(docker logs --since 24h' in line and "grep -Ei 'error|" in line]
        if len(commands) != 1:
            raise ValueError('unexpected log stream')
        original = commands[0]
        pipeline = original.strip()[len('ALL_ERRORS=$('):-1]
        bounded = r'''                            if [[ "${TRADING_PORTFOLIO:-legacy}" == four-v1 &&
                                  "$CONTAINER_NAME" == trading_system-execution-facts ]]; then
                                if ! ALL_ERRORS=$(
                                    __PIPE__ | python3 "$SCRIPT_DIR/morning_split.py" trim-cycles
                                    status=("${PIPESTATUS[@]}")
                                    (( status[0] == 0 && status[1] == 0 && status[2] <= 1 &&
                                       status[3] <= 1 && status[4] == 0 ))
                                ); then
                                    record_result ERROR "成交采集日志读取或过滤失败"
                                    continue
                                fi
                            else
__OLD__
                            fi'''
        source = source.replace(original,bounded.replace('__PIPE__',pipeline).replace('__OLD__',original))
        log_marker = '                            RELEVANT_ERRORS="$classified_errors"'
        if source.count(log_marker) != 1:
            raise ValueError('unexpected classification entrypoint')
        source = source.replace(log_marker, log_marker + r'''
                            if [[ "${TRADING_PORTFOLIO:-legacy}" == four-v1 && -n "$classified_errors" &&
                                  ( "$CONTAINER_NAME" == trading_system-execution-facts ||
                                    "$CONTAINER_NAME" == trading_system-mtpcs-direction-shadow ) ]]; then
                                local remaining
                                if remaining=$(printf '%s\n' "$classified_errors" | python3 "$SCRIPT_DIR/morning_split.py" route "$CONTAINER_NAME"); then
                                    if [[ "$remaining" != "$classified_errors" ]]; then
                                        record_result WARN "$CONTAINER_NAME 业务事件见 07:35，其他错误单列"
                                    fi
                                    RELEVANT_ERRORS="$remaining"
                                else
                                    record_result ERROR "业务事件归类失败，保留原异常"
                                fi
                            fi''')
        if source.count('    check_additional_items\n') != 1:
            raise ValueError('unexpected resource check entrypoint')
        source = source.replace('    check_additional_items\n', r'''    check_additional_items
    if [[ "${TRADING_PORTFOLIO:-legacy}" == four-v1 ]]; then
        local details level message
        if details=$(python3 "$SCRIPT_DIR/morning_split.py" host) && [[ -n "$details" ]]; then
            while IFS=$'\t' read -r level message; do
                case "$level" in
                    OK|WARN|ERROR) record_result "$level" "$message" ;;
                    *) record_result ERROR "无法识别的资源检查结果" ;;
                esac
            done <<< "$details"
        else
            record_result ERROR "日志留存、恢复点及内存压力检查失败"
        fi
    fi
''')
    return source.replace(call, replacement)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    script = render(args.source.read_text())
    subprocess.run(['bash', '-n'], input=script, text=True, check=True)
    with args.output.open('x') as f:
        f.write(script)
