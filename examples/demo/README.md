# Invoice replay demo

The invoice totals 3,400 cents. The expected total is 4,600 cents for three annual seats at 1,200 cents each, a monthly charge of 500 cents, and two support charges at 250 cents each.

1. Follow the [VS Code setup](../../docs/vscode.md). Record the invoice from the repository root.

   ```sh
   uv run rewind record examples/demo/invoice.py -o invoice.db
   ```

2. In the Extension Development Host, set a breakpoint on the final `print` in [invoice.py, line 43](invoice.py#L43). Run **Rewind: Open Trace**, select `invoice.db`, then choose **Continue**. The Locals pane shows `total = 3400`.
3. Run **Rewind: Show Timeline** with `total` in the input. Select **Show timeline** to see where the module's `total` becomes 3,400. Select **Why this value?** and follow `invoice_total(accounts)` → `total = 3400` → `total = 2900` → `account_total(items)` → `subtotal = 2900` → `subtotal = 2400` → `line_amount(item)` → `units = 2`.
4. Click the step beside `units = 2`. The editor jumps to [line 17](invoice.py#L17), where the annual branch subtracts a seat. Expand `item` in Locals to see `quantity = 3` and `unit_price = 1200`. Use **Step In** to see `units = 2` at the return, then **Step Back** to see `units = 3` before the subtraction.
5. Click the timeline range for `3400` to return to line 43. Set a conditional breakpoint on line 17 with `item.quantity == 3`, then choose **Reverse Continue**. It lands just before the subtraction. Removing the annual branch gives 4,600 cents on a new run.
