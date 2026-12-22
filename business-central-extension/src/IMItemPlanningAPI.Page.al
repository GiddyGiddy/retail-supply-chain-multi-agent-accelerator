page 50001 "IM Item Planning API"
{
    PageType = API;
    APIPublisher = 'inventarmind';
    APIGroup = 'planning';
    APIVersion = 'v1.0';
    EntityCaption = 'Item Planning Parameter';
    EntitySetCaption = 'Item Planning Parameters';
    EntityName = 'itemPlanningParameter';
    EntitySetName = 'itemPlanningParameters';
    ODataKeyFields = SystemId;
    SourceTable = Item;
    SourceTableView = where(Type = const(Inventory), "Vendor No." = filter(<> ''));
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
                field(number; Rec."No.")
                {
                    Caption = 'Number';
                }
                field(vendorNumber; Rec."Vendor No.")
                {
                    Caption = 'Vendor Number';
                }
                field(reorderPoint; Rec."Reorder Point")
                {
                    Caption = 'Reorder Point';
                }
                field(safetyStockQuantity; Rec."Safety Stock Quantity")
                {
                    Caption = 'Safety Stock Quantity';
                }
                field(minimumOrderQuantity; Rec."Minimum Order Quantity")
                {
                    Caption = 'Minimum Order Quantity';
                }
                field(orderMultiple; Rec."Order Multiple")
                {
                    Caption = 'Order Multiple';
                }
                field(lastDirectCost; Rec."Last Direct Cost")
                {
                    Caption = 'Last Direct Cost';
                }
                field(leadTimeDays; LeadTimeDays)
                {
                    Caption = 'Lead Time Days';
                }
                field(vendorCurrencyCode; VendorCurrencyCode)
                {
                    Caption = 'Vendor Currency Code';
                }
                field(localCurrencyCode; LocalCurrencyCode)
                {
                    Caption = 'Local Currency Code';
                }
                field(purchased; Purchased)
                {
                    Caption = 'Purchased';
                }
                field(orderingBlocked; OrderingBlocked)
                {
                    Caption = 'Ordering Blocked';
                }
            }
        }
    }

    var
        LocalCurrencyCode: Code[10];
        VendorCurrencyCode: Code[10];
        LeadTimeDays: Integer;
        Purchased: Boolean;
        OrderingBlocked: Boolean;

    trigger OnOpenPage()
    var
        GeneralLedgerSetup: Record "General Ledger Setup";
    begin
        GeneralLedgerSetup.Get();
        LocalCurrencyCode := GeneralLedgerSetup."LCY Code";
    end;

    trigger OnAfterGetRecord()
    var
        Vendor: Record Vendor;
        ItemVendor: Record "Item Vendor";
        LeadTime: DateFormula;
    begin
        VendorCurrencyCode := '';
        LeadTimeDays := -1;
        Purchased := Rec."Replenishment System" = Rec."Replenishment System"::Purchase;
        OrderingBlocked := true;
        if not Vendor.Get(Rec."Vendor No.") then
            exit;
        VendorCurrencyCode := Vendor."Currency Code";
        OrderingBlocked := Rec.Blocked or Rec."Purchasing Blocked" or (Vendor.Blocked <> Vendor.Blocked::" ");

        // Same precedence BC uses without stockkeeping units: item vendor, item, then vendor.
        if ItemVendor.Get(Vendor."No.", Rec."No.", '') then
            LeadTime := ItemVendor."Lead Time Calculation";
        if Format(LeadTime) = '' then
            LeadTime := Rec."Lead Time Calculation";
        if Format(LeadTime) = '' then
            LeadTime := Vendor."Lead Time Calculation";
        if Format(LeadTime) <> '' then
            LeadTimeDays := CalcDate(LeadTime, Today()) - Today();
    end;
}
