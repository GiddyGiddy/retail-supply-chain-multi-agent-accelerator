query 50002 "IM Location Stock API"
{
    QueryType = API;
    APIPublisher = 'inventarmind';
    APIGroup = 'planning';
    APIVersion = 'v1.0';
    EntityCaption = 'Location Stock';
    EntitySetCaption = 'Location Stocks';
    EntityName = 'locationStock';
    EntitySetName = 'locationStocks';

    elements
    {
        dataitem(ledger; "Item Ledger Entry")
        {
            // Open entries carry what is left, so their sum is the stock.
            DataItemTableFilter = Open = const(true);

            column(itemNumber; "Item No.")
            {
            }
            column(locationCode; "Location Code")
            {
            }
            column(quantity; "Remaining Quantity")
            {
                Method = Sum;
            }
            dataitem(location; Location)
            {
                DataItemLink = Code = ledger."Location Code";
                SqlJoinType = LeftOuterJoin;

                column(inTransit; "Use As In-Transit")
                {
                }
            }
        }
    }
}
