table 50100 "Freight Shipment"
{
    fields
    {
        field(1; "Entry No."; Integer) { }
        field(2; "Carrier Code"; Code[20])
        {
            TableRelation = "Freight Carrier".Code;

            trigger OnValidate()
            begin
                CheckCarrier();
            end;
        }
        field(3; "Customer No."; Code[20])
        {
            TableRelation = Customer."No.";
        }
        field(4; Status; Enum "Freight Status") { }
    }

    trigger OnInsert()
    begin
        CheckCarrier();
    end;

    local procedure CheckCarrier()
    var
        Carrier: Record "Freight Carrier";
    begin
        Carrier.Get("Carrier Code");
    end;
}

table 50101 "Freight Carrier"
{
    fields
    {
        field(1; "Code"; Code[20]) { }
    }
}

enum 50100 "Freight Status" implements "Freight Handler"
{
    value(0; Open) { }
    value(1; Shipped) { }
}

interface "Freight Handler"
{
    procedure Handle(var Shipment: Record "Freight Shipment"): Boolean;
}

page 50100 "Freight Shipment List"
{
    PageType = List;
    SourceTable = "Freight Shipment";
    CardPageId = "Freight Shipment Card";

    actions
    {
        area(Processing)
        {
            action(Post)
            {
                RunObject = Codeunit "Freight Mgt.";
            }
            action(Refresh)
            {
                trigger OnAction()
                begin
                    Rec.CheckCarrier();
                end;
            }
        }
    }
}

codeunit 50100 "Freight Mgt."
{
    TableNo = "Freight Shipment";

    trigger OnRun()
    begin
        Post(Rec);
    end;

    procedure Post(var Shipment: Record "Freight Shipment")
    var
        Events: Codeunit "Freight Events";
    begin
        Shipment.Status := "Freight Status"::Shipped;
        Shipment.Modify();
        Events.OnAfterPostShipment(Shipment);
        Page.Run(Page::"Freight Shipment List");
    end;
}

codeunit 50101 "Freight Events"
{
    [IntegrationEvent(false, false)]
    procedure OnAfterPostShipment(var Shipment: Record "Freight Shipment")
    begin
    end;
}

codeunit 50102 "Freight Subscribers"
{
    [EventSubscriber(ObjectType::Codeunit, Codeunit::"Freight Events", 'OnAfterPostShipment', '', false, false)]
    local procedure HandlePosted(var Shipment: Record "Freight Shipment")
    begin
        Shipment.Rename('X');
    end;

    [EventSubscriber(ObjectType::Codeunit, Codeunit::"Sales-Post", 'OnAfterPostSalesDoc', '', false, false)]
    local procedure HandleSalesPosted(var SalesHeader: Record "Sales Header")
    begin
    end;
}

tableextension 50100 "Customer Freight Ext" extends Customer
{
    fields
    {
        field(50100; "Preferred Carrier"; Code[20])
        {
            TableRelation = "Freight Carrier".Code;
        }
    }
}

permissionset 50100 "Freight All"
{
    Assignable = true;
    Permissions =
        tabledata "Freight Shipment" = RIMD,
        codeunit "Freight Mgt." = X;
}
