# What will the new quote cost us?

Try this with two fictional supplier quotes. The order of the rows changed. One product disappeared and another was added. Matching on row position or treating the new item as a replacement gives the wrong answer.

## In Slack

After [Slack setup](../../docs/slack.md#install-a-test-app), attach [previous.csv](previous.csv) and [current.csv](current.csv) in a DM to Sandstorm. The general assistant needs permission to read and write files. Send this request with the attachments.

> Compare these quotes by SKU using last month's quantities. What is the monthly impact on items in both files? Flag new and missing items separately. Return changes.csv with only the changed matches, largest increase first.

## From a terminal

With the [CLI and credentials ready](../../docs/getting-started.md#start-a-project), run this from the repository root. This live task uses E2B and model credits. The [example project](sandstorm.json) enables only Read and Write.

```sh
cd examples/price-check
ds run "Compare previous.csv and current.csv by SKU using last month's quantities. What is the monthly impact on items in both files? Flag new and missing items separately. Return changes.csv with only the changed matches, largest increase first." \
  -f previous.csv -f current.csv --output-dir results
```

## Check the answer

For the four matched products, the new quote adds **€130 per month**. Thermal rolls add €120, parcel labels add €50 and cheaper courier bags save €40. Packing tape is unchanged. Fragile stickers (S01) are missing. Recyclable stickers (S02) are new and have no quantity. Neither belongs in the total.

Compare the rows with [expected.csv](expected.csv). This is a hand-checked reference. The model may label columns differently.
