query 50004 "IM Transfer Line API"
{
    QueryType = API;
    APIPublisher = 'inventarmind';
    APIGroup = 'planning';
    APIVersion = 'v1.0';
    EntityCaption = 'Open Transfer Line';
    EntitySetCaption = 'Open Transfer Lines';
    EntityName = 'openTransferLine';
    EntitySetName = 'openTransferLines';

    elements
    {
        dataitem(line; "Transfer Line")
        {
            // Lines created by partial shipments would count the same goods twice.
            DataItemTableFilter = "Derived From Line No." = const(0);

            column(documentNumber; "Document No.")
            {
            }
            column(lineNumber; "Line No.")
            {
            }
            column(itemNumber; "Item No.")
            {
            }
            column(fromLocationCode; "Transfer-from Code")
            {
            }
            column(toLocationCode; "Transfer-to Code")
            {
            }
            column(outstandingQuantity; "Outstanding Qty. (Base)")
            {
            }
            column(inTransitQuantity; "Qty. in Transit (Base)")
            {
            }
            column(shipmentDate; "Shipment Date")
            {
            }
            column(receiptDate; "Receipt Date")
            {
            }
        }
    }
}
