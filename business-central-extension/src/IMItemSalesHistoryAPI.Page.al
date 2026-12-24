page 50013 "IM Item Sales History API"
{
    PageType = API;
    APIPublisher = 'inventarmind';
    APIGroup = 'planning';
    APIVersion = 'v1.0';
    EntityCaption = 'Item Sales History';
    EntitySetCaption = 'Item Sales History';
    EntityName = 'itemSalesHistoryEntry';
    EntitySetName = 'itemSalesHistory';
    ODataKeyFields = SystemId;
    SourceTable = "Item Ledger Entry";
    // Posted sales and returns only; no customer, price or cost fields.
    SourceTableView = where("Entry Type" = const(Sale));
    Editable = false;
    InsertAllowed = false;
    ModifyAllowed = false;
    DeleteAllowed = false;
    Extensible = false;

    layout
    {
        area(Content)
        {
            repeater(Group)
            {
                field(id; Rec.SystemId)
                {
                    Caption = 'Id';
                }
                field(itemNumber; Rec."Item No.")
                {
                    Caption = 'Item Number';
                }
                field(locationCode; Rec."Location Code")
                {
                    Caption = 'Location Code';
                }
                field(postingDate; Rec."Posting Date")
                {
                    Caption = 'Posting Date';
                }
                field(quantity; Rec.Quantity)
                {
                    Caption = 'Quantity';
                }
            }
        }
    }
}
